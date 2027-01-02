"""Background runner for Word translation tasks."""

from __future__ import annotations

import json
import errno
import os
import queue
import re
import shutil
import tempfile
import threading
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from collections.abc import Mapping, Sequence
from typing import Any, Callable, Iterable

from loguru import logger

from core.call_ledger import with_purpose
from core import prompt_v2, tm_manager
from core.source_layout import SourceLayout
from core.local_endpoint import runtime_mode, settings_runs_locally
from core.zh_hant import fix_translation, is_traditional_chinese, to_traditional
from core.runner_base import BaseTaskRunner
# core/text_runner_shared.py 里的共用步骤按 `本模块.名字` 取辅助函数（测试 patch 才生效），
# 本文件里只为它留着的导入标了 noqa: F401，不要当没用的删掉。
from core.text_runner_shared import TextRunnerSharedMixin
from core.api_concurrency_control import (
    ApiCredentialRejectedError,
    ApiKeyTemporarilyUnavailableError,
    handle_api_concurrency_limit,
)
from core.api_config_check import check_translation_api_config
from core.api_scheduler import (
    API_REQUEST_CATEGORY_NORMAL,
    API_REQUEST_CATEGORY_RECOVERY,
    ApiSchedulerAcquireCancelled,
    WeightedApiScheduler,
)
from core import bilingual_writer
from core.output_guard import wrote
from core.output_metadata import (
    build_translation_metadata,
    metadata_parameters,
    write_translation_metadata,
)
from core.coverage_arbitration import ARBITRATION_ISSUE, RETRANSLATE_IDENTICAL, RETRANSLATE_MODEL
from core.coverage_arbitration import settle_rewritten_units  # noqa: F401 - text_runner_shared 从这里取
from core.coverage_review import arbitrate_coverage_units
from core.translation_coverage import format_ignored_coverage_report  # noqa: F401
from core.word_coverage import (
    build_word_coverage_plan,
    coverage_marked_sources,
    write_untranslated_docx,
)
from core.connection_switch_report import switch_reason
from core.engine_dispatcher import (
    build_engine,
    build_role_engine,
    get_system_prompt,
    smart_context_enabled,
    is_local_engine_name,
)
from core.concurrent_calls import map_concurrently, run_in_background, wait_result  # noqa: F401
from core.document_profile import (
    append_profile,
    is_context_sensitive,
    request_document_profile,  # noqa: F401
)
from core.document_terms import _LATIN_STOP, _cjk_ok
from core.key_info_check import REVIEW_PROBLEM as KEY_INFO_PROBLEM
from core.key_info_check import KeyInfoIssue, review_detail
from core.term_session import TaskTermSession
from core.translation_review import AmountReview, ReviewItem, review_translations
from core.language_registry import (
    AUTO_SOURCE_LANG,
    build_lang_pair,
    get_default_source_lang,
    get_source_lang_display,  # noqa: F401
    get_target_lang_display,  # noqa: F401
    get_tm_language_pairs,  # noqa: F401
    is_auto_source_lang,
)
from core.language_preflight import (
    LANGUAGE_PREFLIGHT_SYSTEM_PROMPT,  # noqa: F401
    LanguagePreflightResult,
    TranslationLanguageResult,
    build_language_preflight_prompt,  # noqa: F401
    preflight_files,  # noqa: F401
)
from core.mixed_language import (
    DEFAULT_MIXED_MAX_BATCH_CHARS,
    MIXED_ACTION_EXISTING_BILINGUAL,
    MIXED_ACTION_FOREIGN_NOISE,
    MIXED_ACTION_UNCERTAIN,
    MIXED_MARK_FOREIGN_NOISE,
    MIXED_MARK_UNRESOLVED,
    MixedLanguageResult,
    MixedLanguageRunStats,
    collapse_echoed_repeat,
    translate_mixed_language_texts,
)
from core.model_roles import ROLE_TRANSLATION, connection_key_overrides, resolve_effective_model_config
from core.batch_tiers import remember as remember_batch_tier, task_sizer
from core.strong_retry import strong_retry_for
from core.surface_rate import engine_settings_for_rate, resolve_surface_rate
from core.residual_classifier import (
    check_heading_consistency,
    is_section_heading_source,
)
from core.residual_repair import (
    DEFAULT_REPAIR_BREAKER_THRESHOLD,
    DEFAULT_REPAIR_MAX_UNITS,
    REPAIR_METHOD_LABELS,
)
from core.review_context import contexts_by_file
from core.resume_detection import (
    baseline_missing_source_texts,
    baseline_rejection_reason,
    continued_from,
    pick_source_folder_baseline,
    match_previous_output,
)
from core.task_logger import TaskLogger
from core.process_artifacts import ProcessArtifacts
from core.source_side_content import record_output, side_digest
from core.file_progress import FileProgressReporter
from core.tm_hygiene import sanitize_tm_pairs, tm_hygiene_log_lines
from core.task_runner import (
    DoneMsg,
    ErrorMsg,
    ProgressMsg,
    StatusMsg,
    StoppedMsg,
    TaskStopped,
    split_log_prefix,
    user_facing_reason,
)
from core.translation_filter import (
    drop_file_texts_ruled_out_after_preflight,
    is_same_han_spelling_in_chinese,
)
from core.translation_protocol import (
    REPLACE_TRANSLATION_PREFIX,
    extract_replace_translation,
    is_replace_translation,
    should_store_translation_in_tm,
)
from core.word_converter import (
    convert_doc_to_docx,
    is_legacy_word_doc,
)
from core.header_footer_channel import (
    HEADER_FOOTER_BATCH_SIZE,
    RESOLUTION_MODEL_APPEND,
    build_header_footer_payload,
    build_header_footer_prompt,
    line_has_foreign_content,
    parse_header_footer_response,
    resolve_header_footer_lines,
)
from docx import Document

from core import office_parse_cache, word_document
from core.parse_cache import SingleFlightCancelled, task_scope
from core.word_document import (
    WordFileItem,
    WordFrontMatterBoundary,
    WordSegment,
    build_word_output_dir,  # noqa: F401 - retained as a patch seam for legacy tests/plugins
    detect_hidden_word_content,
    docx_has_possible_automatic_numbering,
    extract_word_header_footer_segments,
    extract_word_segments,
    extract_word_story_segments,
    cell_line_groups,
    find_word_front_matter_boundary_for_path,
    normalize_docx_automatic_numbering,
    write_bilingual_docx,
)
from core.word_inline_marks import (
    PLACE_MARKS_GROUP,
    InlineMarkEngine,
    place_marks,
    same_text,
    unmark,
)
from core.word_layout_fixes import join_wrapped_line_breaks_in_file
from core.word_revisions import REVISION_MODE_TRANSLATE, RevisionWriteStats, normalize_revision_mode
from core.number_units import is_kept_measurement
from core.nothing_translated import NothingTranslatedError, nothing_translated_message
from core.unit_order import build_word_order as build_word_unit_order
from core import typography_step
from core.context_pack import ContextPack, has_anaphora
from core.prompt_cache import append_batch_block
from translator_adapter.labels import normalize_label
from core.translation_core.rules_memory import final_text as tm_final_text
from core.translation_core.rules_memory import store_pairs, write_memory_safely
from core.translation_core.rules_task import ResidualRepairOutcome
from core.translation_core import resume_ledger
from core.translation_core.task_flow import TaskCoreFlow
from core.review_edit import record as review_record
from core.review_edit import replay as review_replay
from core.translation_core.task_job import TaskJob
from core import full_review_step
from core.word_batching import (
    WordBatchRunStats,
    _join_translated_parts,
    _split_long_word_text,
    estimate_api_request_weight,
    translate_word_texts,
)
from core.output_name_translation import avoid_bilingual_name_collision, translate_output_stem
from core.word_numbering import (
    DEEP_LEVEL_NOTICE,
    NumberingWriteStats,
    collect_numbering_templates,
    translate_numbering_templates,
)
from core.word_rewrite_check import headers_match, numbering_matches
from core.phase_progress import PhaseProgress
from core.prompt_cache import carry_meter
from core.request_log import BatchRequestLog
from engines.base_engine import engine_supports_chat, strip_markdown_json
from core.markup_wrappers import output_may_miss_text, unwrap_wrapper_tags
from core.word_positions import attach_word_positions
from settings import AppSettings, current_key_overrides, provider_key_overrides
# 以下名字已拆到 core.word_quality_report，这里原样再导出，保持旧的导入路径可用。
from core.word_quality_report import (  # noqa: F401
    _WORD_REVIEW_MARK_PRIORITY,
    _POST_WRITE_COVERAGE_ISSUE_LIMIT,
    _set_review_mark,
    _add_quality_issues,
    _word_cell_line_mismatch_issue,
    _word_write_issue,
    RESIDUAL_PROBLEM,
    _append_post_write_coverage_issues,
    _append_residual_cjk_issues,
    _apply_mixed_language_word_results,
    _build_source_excerpt,
    _merge_sentences,
    _format_location_label,
    _format_output_location_label,
    _build_translation_scope_lines,
    _WORD_ISSUE_SEVERITY_LABELS,
    _write_word_quality_report,
)
from core.word_recovery_pool import (  # noqa: F401  moved, re-exported
    _CJK_RE,
    _FOREIGN_RUN_RES,
    _FOREIGN_SCRIPTS,
    _FOREIGN_SCRIPT_RES,
    _MainTranslationDrainGate,
    _SEMANTIC_MIN_LENGTH_RATIO,
    _SEMANTIC_RESIDUAL_CJK_COUNT_BLOCK,
    _SEMANTIC_RESIDUAL_CJK_RATIO_BLOCK,
    _SEMANTIC_VERDICT_EQUIVALENT,
    _SEMANTIC_VERDICT_LABELS,
    _SEMANTIC_VERDICT_NOT_EQUIVALENT,
    _SEMANTIC_VERDICT_UNCERTAIN,
    _SemanticArbitrationResult,
    _TARGET_SCRIPTS,
    _WordRecoveryOutcome,
    _WordRecoveryPool,
    _WordRecoveryState,
    _WordRecoveryTicket,
    _WordRetryEvaluation,
    _build_semantic_arbitration_prompt,
    _candidate_validation_text,
    _evaluate_word_translation,
    _iter_source_location_labels,
    _run_semantic_arbitration,
    _semantic_candidate_is_eligible,
    _semantic_review_validation,
    _source_position_count,
    _sources_position_count,
    _unexpected_script_fragments,
    _unexpected_script_issue,
)

_HEADER_FOOTER_KINDS = ("header", "footer")
_WORD_RECOVERY_NORMAL_SOFT_RATIO = 0.8

# 「保护封面和目录」上报到前端的标题文字截断长度——正常标题（如「第一章 工程概况」）
# 远短于这个长度，只有正文标题识别跑偏、把整段正文当标题时才会触顶，截断避免把大段
# 文字塞进任务日志/结果面板。
_FRONT_MATTER_HEADING_DISPLAY_LIMIT = 60


def _publish_word_file(staged_path: Path, final_path: Path) -> None:
    """Publish a process-store file, including when app data is another volume."""
    try:
        os.replace(staged_path, final_path)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    final_stage = final_path.with_name(
        f".{final_path.name}.{os.urandom(4).hex()}.partial"
    )
    try:
        shutil.copy2(staged_path, final_stage)
        os.replace(final_stage, final_path)
        staged_path.unlink(missing_ok=True)
    except BaseException:
        final_stage.unlink(missing_ok=True)
        raise

# 残留修复阶梯的护栏值与方法中文名只在 core/residual_repair 维护一份（Excel 共用）
_RESIDUAL_REPAIR_MAX_UNITS = DEFAULT_REPAIR_MAX_UNITS
_RESIDUAL_REPAIR_BREAKER_THRESHOLD = DEFAULT_REPAIR_BREAKER_THRESHOLD
_RESIDUAL_REPAIR_METHOD_LABELS = REPAIR_METHOD_LABELS


def _truncate_front_matter_heading(text: str, limit: int = _FRONT_MATTER_HEADING_DISPLAY_LIMIT) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _front_matter_report(front_matter: WordFrontMatterBoundary, *, requested: bool) -> dict:
    """把 WordFrontMatterBoundary 转成可以原样塞进 file_results / DoneMsg.files 的展示结构。

    requested 单独保留，是因为前端要能区分"这个文件没开保护"和"开了保护但没找到正文
    标题"——两者都表现为 protected_paragraph_count == 0，但对用户的含义完全不同。
    """
    return {
        "requested": bool(requested),
        "found": bool(front_matter.found),
        "protected_paragraph_count": front_matter.protected_paragraph_count,
        "heading_text": _truncate_front_matter_heading(front_matter.heading_text),
    }


@dataclass(frozen=True)
class _PreparedWordSource:
    path: Path
    method: str
    temp_paths: tuple[Path, ...] = ()
    fallback_messages: tuple[str, ...] = ()
    labels_seen: int = 0
    labels_prepended: int = 0
    conversion_method: str = "not_required"
    conversion_fidelity: str = "not_required"
    numbering_method: str = "python_conservative"
    numbering_fallback_messages: tuple[str, ...] = ()
    # 保留为 Word 自动编号的段数（成品里仍是自动编号，见 core/word_numbering.py）。
    numbering_kept: int = 0


_CJK_TARGET_PREFIXES = ("zh", "ja", "ko")


_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def _translation_in_unexpected_cjk(source: str, translation: str | None, target_lang: str) -> bool:
    """A Latin-script target whose "translation" of CJK-free text came back in CJK."""
    target = str(target_lang or "").strip().lower()
    # 自定义目标语言不知道用什么文字写（粤语、客家话用汉字），不查。
    if not target or target.startswith(_CJK_TARGET_PREFIXES) or target.startswith("x-custom-"):
        return False
    text = str(translation or "")
    if not text or text.strip() == str(source or "").strip():
        return False
    return not _CJK_RE.search(str(source or "")) and bool(_CJK_RE.search(text))


_MARK_ORIGIN_LABELS = {
    None: "没经过带标记的翻译（记忆库、夹杂多种语言等）",
    "ok": "定稿后译文被改过",
    "partial": "翻译时标记没回齐",
    "parts_edited": "超长段落：各块译文和定稿对不上",
    "parts_lost": "超长段落：有一块的标记补不上",
}
_SLOT_RE_FOR_LOG = re.compile(r"<\s*x\s*\d+\s*/\s*>", re.IGNORECASE)
_PLACE_REASON_LABELS = {"no_answer": "没拿到回答", "broken": "标记仍对不上", "text": "改了译文文字"}


def _log_unplaced_marks(failed, outcomes: dict[str, str], reasons: dict[str, str]) -> None:
    """放不回原位、按整段写法写回的段落：只记来源、原因和占位符个数（排查用，不含原文）。"""
    origins = Counter(_MARK_ORIGIN_LABELS[outcomes.get(source)] for source, _marked in failed)
    causes = Counter(_PLACE_REASON_LABELS.get(reasons.get(source, ""), "未补标记") for source, _marked in failed)
    slots = sorted((len(_SLOT_RE_FOR_LOG.findall(marked)) for _source, marked in failed), reverse=True)
    logger.info(
        f"Word 段内格式：{len(failed)} 段按整段写法写回；来源："
        + "、".join(f"{label} {count}" for label, count in origins.most_common())
        + "；补标记："
        + "、".join(f"{label} {count}" for label, count in causes.most_common())
        + f"；各段占位符个数 {slots}"
    )


class WordTaskRunner(TextRunnerSharedMixin, BaseTaskRunner):
    """Run the Word translation pipeline on a background thread."""

    _RUNNER_MODULE = __name__
    _COVERAGE_UNIT_NOUN = "处"

    # 统一核心的 shell 在送模型前设上（getattr 读，没设过就当没有）；这里只声明类型。
    _context_pack: Any
    _term_session: Any
    _term_pair_for_text: Any

    def __init__(
        self,
        file_items: list[WordFileItem],
        settings: AppSettings,
        source_root: Path | str | None = None,
        source_lang: str | None = None,
        key_overrides: dict[str, str] | None = None,
        api_scheduler: WeightedApiScheduler | None = None,
        untranslated_only: bool = False,
        protect_front_matter: bool = False,
        translate_headers_footers: bool = False,
        allow_doc_fallback: bool = False,
        resume_output_dir: str | None = None,
        term_file_paths: list[Path] | None = None,
        batch_output_dir: str | None = None,
        document_profile: str | None = None,
        revision_mode: str = "skip",
        resume_records: tuple[Any, Any] | None = None,
        connection_chain: tuple[str, ...] = (),
    ):
        self._files = file_items
        #: 开始时定下的翻译连接和备用，按顺序；只有一条时不换。
        self._connection_chain = tuple(connection_chain or ())
        self._continued_from: dict[str, dict[str, float]] = {}
        self._side_digests: dict[str, str] = {}
        # 调用方已经写好的文档说明（PDF 转 Word：任务开始时为整份 PDF 写的那一段）。给了就
        # 直接用，不再请模型通读一遍；空字符串表示这次不用说明。None 时按「自动识别场景」自己写。
        self._preset_profile = document_profile
        # 记忆库词条「只在…中生效」按这些路径判断；PDF 转 Word 传原 PDF，不传时按要翻译的文件。
        # 嵌在 PDF 任务里跑时外层的续译记录（这次的、上次的）：已付费的回答记在那里，停下后接着翻不重付。
        self._outer_resume_records = resume_records
        self._term_file_paths = list(term_file_paths) if term_file_paths else None
        self._settings = settings
        self._source_root = Path(source_root) if source_root else None
        self._source_lang = str(source_lang or settings.source_lang or "zh").strip() or "zh"
        self._key_overrides = dict(key_overrides or {})
        self._api_scheduler_override = api_scheduler
        # 本次任务的速率与重试；_run 里按任务实际用的连接重新取一次。
        self._rate = resolve_surface_rate(settings, "word")
        self._word_batch = self._rate.word_batch_settings()
        self._untranslated_only = bool(untranslated_only)
        # 请求全部失败、任务因此失败时：没拿到译文的段数和原因（PDF 转 Word 据此判断整份文件）。
        self.nothing_translated_count = 0
        self.nothing_translated_reason = ""
        self._protect_front_matter = bool(protect_front_matter)
        self._translate_headers_footers = bool(translate_headers_footers)
        self._allow_doc_fallback = bool(allow_doc_fallback)
        # 未接受的修订怎么处理：skip（默认，保持原文）或 translate（连修订一起翻，标记保留）。
        # 缺省必须是 skip——旧客户端不传这个字段，不能被改掉修订里的原文。
        self._revision_mode = normalize_revision_mode(revision_mode)
        # 段内有局部格式的原文 → 带标记的原文；翻译时由 InlineMarkEngine 换上（core/word_inline_marks.py）
        self._marked_sources: dict[str, str] = {}
        # 原文 → {占位符编号: 说明}（公式的线性文字），补标记时给模型看
        self._slot_hints: dict[str, dict[int, str]] = {}
        # 补标记试满仍放不进去、放到句末的公式：原文 → [(第几行, 开始, 结束)]，写回时标黄加批注
        self._formula_flags: dict[str, list[tuple[int, int, int]]] = {}
        # 行数对不上、但复查判定译文与原文意思一致的表格格子：整格只写译文
        self._layout_only_cells: set[str] = set()
        # 自动识别时每个文件自己认出的原文语言（路径 → 语言，认不出为 auto）。写出和
        # 成品体检按这个判，不用全批第一个认出的语言：英文件 A、日文件 B 同批译中文时，
        # 按 A 的英文去判，B 里只有汉字的段落付费翻了却在写出时被筛掉（#283 复查）。
        self._file_source_langs: dict[str, str] = {}
        self._inline_mark_engine: InlineMarkEngine | None = None
        self._word_facts_session = office_parse_cache.WordFactsSession(
            protect_front_matter=self._protect_front_matter,
            revision_mode=self._revision_mode,
            should_stop=self.stop_requested,
        )
        self._resume_output_dir = Path(resume_output_dir) if resume_output_dir else None
        # 同一批任务共用的输出文件夹；设了就不再新建自己的。
        self._batch_output_dir = Path(batch_output_dir) if batch_output_dir else None
        self._queue: queue.Queue = queue.Queue()
        self._file_progress = FileProgressReporter(
            self._queue, self._files, self._source_root
        )
        self._file_progress.emit_many("waiting", "extract")
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # 用户按了停止。持续限流时 runner 自己也会置 _stop_event 收尾，那不是用户
        # 停止：停止说明要保留限流原因，没翻成的段落照常标记复核。
        self._user_stop_requested = False
        self._task_logger = TaskLogger(enabled=True)
        # 「翻译」这一段把所有要等模型的步骤都算进来：识别原文语言、主批次、
        # 单段重试和复查、补译遗留原文。只算主批次的话，后面几步进行时进度条
        # 停在 80% 一动不动，有时占了整个任务一大半的时间。
        self._translate_progress = PhaseProgress(
            self._queue.put,
            phase_index=2,
            phase_total=3,
            phase_name="翻译",
            steps=(("detect", 5), ("batches", 80), ("recovery", 9), ("repair", 6)),
        )

    @property
    def task_id(self) -> str:
        return self._task_logger.task_id

    def _before_start(self) -> None:
        self._user_stop_requested = False

    def stop(self) -> None:
        self._user_stop_requested = True
        super().stop()

    def _log_connection_switch(self, previous, current, failure_kind, _error) -> None:
        self._log("WARN", f"已切换连接：{previous.display_label} → {current.display_label}（{switch_reason(failure_kind)}）")

    def _log_front_matter_boundary(
        self, file_name: str, front_matter: WordFrontMatterBoundary
    ) -> None:
        """按文件汇报「保护封面和目录」的判定结果——找不到正文标题绝不能默默生效。"""
        if not self._protect_front_matter:
            return
        if front_matter.found:
            self._log(
                "INFO",
                (
                    f"  → [前置内容保护] {file_name}：跳过开头 "
                    f"{front_matter.protected_paragraph_count} 段，正文从"
                    f"「{_truncate_front_matter_heading(front_matter.heading_text)}」开始。"
                ),
            )
        else:
            self._log(
                "WARNING",
                (
                    f"  → [前置内容保护] {file_name}：未能识别出正文标题，"
                    "前置内容保护未生效，本文件将按未保护方式正常处理。"
                ),
            )

    def _source_layout(self) -> SourceLayout:
        """译文在输出文件夹里的位置：根外同名的各放进来源文件夹名的子文件夹（#288）。"""
        layout = getattr(self, "_cached_source_layout", None)
        if layout is None:
            layout = SourceLayout([item.path for item in self._files], self._source_root)
            self._cached_source_layout = layout
        return layout

    def _resolve_resume_process_path(
        self, file_item: WordFileItem, *, target_lang: str, source_lang: str
    ) -> Path | None:
        """续译：定位这个文件上次的双语产物，作为本次翻译链路的输入底稿。

        找不到候选、候选文件已不存在，都视为没有可用底稿——调用方据此退回按
        源文件正常处理。底稿是否读得出、建不建得出补译计划，留给调用方在真正
        拿它建计划时兜底，这里不重复开一遍文档，重复不了两遍的判定。
        """
        if self._resume_output_dir is None:
            return None
        try:
            # match_previous_output 的第二个参数是「相对目录」（不含文件名），
            # 和写译文时用的是同一个位置，根外同名文件的子文件夹也算在内。
            rel_dir = self._source_layout().subdir(file_item.path)
            if self._settings.word_output.output_mode == "source_folder":
                candidate = pick_source_folder_baseline(
                    file_item.path,
                    target_lang,
                    "word",
                    source_lang=source_lang,
                )
            else:
                candidate = match_previous_output(
                    self._resume_output_dir,
                    str(rel_dir),
                    file_item.path.name,
                    target_lang,
                    "word",
                )
        except Exception as exc:
            logger.debug(f"续译底稿定位失败原始错误 {file_item.name}：{exc!r}")
            self._log(
                "WARNING",
                f"查找 {file_item.name} 的上次翻译结果时出错，本次将完整翻译："
                + user_facing_reason(exc, fallback="查找时出错。"),
            )
            return None
        if candidate is None:
            return None
        candidate = Path(candidate)
        return candidate if candidate.is_file() else None

    def _arbitrate_coverage_pairs(
        self,
        coverage_plan,
        *,
        engine,
        api_scheduler,
        target_lang: str,
        source_lang: str,
        lang_pair: str | None,
        concurrency: int,
        file_name: str,
        file_identity: str,
        quality_issues: list[dict],
        review_marks: dict[str, str],
        resumed: bool = False,
    ) -> None:
        """复核「这一段中文的下一段真的是它的译文吗」，判错的打回去重新翻译。

        判定与模型接线都在 :mod:`core.coverage_review`，Excel 走同一份；这里只负责
        把结论翻译成 Word 报告里的条目和底色。

        ``resumed``：用的是上次的双语底稿、这次也写双语；只有这时才认上次的定稿、不重复写一样的译文。
        """
        # 归修订那一路的位置（「修订一起翻译」）不复核：判错了常规补译也不会去补它。
        outcome = arbitrate_coverage_units(
            coverage_plan.ordinary_units,
            engine=engine,
            api_scheduler=api_scheduler,
            target_lang=target_lang,
            source_lang=source_lang,
            lang_pair=lang_pair,
            concurrency=concurrency,
            file_name=file_name,
            log=self._log,
            stop_event=self._stop_event,
            scheduler_label="Word 补译复核",
            previous_finals=(lambda: self._previous_finals("word", target_lang)) if resumed else None,
        )
        if outcome is None:
            return
        for review in outcome.retranslated:
            unit = review.unit
            judged = review.reason == RETRANSLATE_MODEL
            identical = review.reason == RETRANSLATE_IDENTICAL
            if judged:
                # 模型确实判了"旁边那条不是这一段的译文"：程序只能补一条新译文上去，
                # 没法替用户判断旧的那条是错配、是别处漏过来的、还是压根不该在这儿。
                # 要对着原件看，所以归进「疑似原文异常」一起上底色。
                _set_review_mark(
                    review_marks, unit.source_text, MIXED_MARK_FOREIGN_NOISE
                )
            # 没问出结果的那批不上底色。接口抖一下就是整整一批（25 对）落到 uncertain，
            # 给它们全涂上红底，用户点开发现全是好好的译文——底色一失信，真正判出问题
            # 的那几段就跟着一起被跳过了。这一类只在报告里留一行。
            quality_issues.append(
                {
                    "file": file_identity,
                    "kind": unit.kind,
                    "location": unit.location,
                    # 补译计划（core/word_coverage.py）的单元格编号是全文连着数的。
                    "cell_numbering": "document",
                    "location_label": _format_location_label(unit.location),
                    "section_path": unit.section_path or "正文",
                    "snippet": _build_source_excerpt(unit.source_text),
                    "problem": (
                        "紧邻段落与本段完全相同，疑似未翻译"
                        if identical
                        else "紧邻段落不是这一段的译文"
                        if judged
                        else "无法判定紧邻段落是否为本段的译文"
                    ),
                    "status": (
                        (
                            "已按未翻译处理并补充译文；原有紧邻内容保持不变，但很可能不是本段的译文，"
                            "请对照源文件人工核对并修改。"
                        )
                        if judged
                        else (
                            "已按未翻译处理并补上译文，原有内容保持不变。"
                            if identical
                            else "未取得判定结果，已从严按未翻译处理并补上译文，原有内容保持不变。"
                        )
                    ),
                    "severity": "needs_review" if judged else "resolved",
                }
            )
            if resumed:
                unit.data[ARBITRATION_ISSUE] = quality_issues[-1]

    def _split_header_channel_lines(
        self,
        segments: Iterable[WordSegment],
        *,
        identity: str,
        source_lang: str,
        entries: list[tuple[str, WordSegment]],
    ) -> set[str]:
        """把「行里已经混着非源语言内容」的页眉页脚行挑到专用通道，其余照常返回。

        典型是中文项目名后面紧挨着合同上签的法文法定译名，再跟一段还没翻的中文。
        这种行整条走正常通道，模型会把整行重翻一遍，签在合同上的那个译名就被改写了。
        补译和全译两条路都走这一步——同一份文档换个模式跑，页眉不该有两种结果。
        """
        normal: set[str] = set()
        for segment in segments:
            # 自动识别源语言时整份文件的语言还没定，调用方传的是默认源语言（中文）：法文页脚
            # 「Méthodologie… – Page 1」就被当成「中文行里夹着外文」送进专用通道，只输出译文
            # 也成了原文后面接译文（本机实测）。这时按这一行自己有没有汉字判断。
            line_lang = source_lang or ("zh" if _HAN_RE.search(segment.source) else "")
            if segment.kind in _HEADER_FOOTER_KINDS and line_has_foreign_content(
                segment.source, source_lang=line_lang
            ):
                entries.append((identity, segment))
            else:
                normal.add(segment.source)
        return normal

    def _resolve_header_footer_lines(
        self,
        entries: list[tuple[str, WordSegment]],
        *,
        engine,
        api_scheduler: WeightedApiScheduler | None,
        tm_manager,
        tm_language_pairs: list[str],
        target_lang: str,
        source_lang: str,
        global_translations: dict[str, str],
        body_texts: set[str],
        quality_issues: list[dict],
    ) -> None:
        """页眉页脚里「已经混着译文」的行走这一趟，结果并进 global_translations。

        这些行的规矩和正文不一样：行里凡是不属于源语言的内容，都当成已经定稿的译名
        （合同上签的法文名往往不是字面直译，而且目标语言可能是英文——按目标语言判会
        把它当成没翻），一个字符都不许改，只补缺的那截。机器验收只认一条硬规则：原
        行的每一个片段都要原样按顺序出现在成品里；验不过就退回「只把新译文接在行尾」，
        再不行就整行不动——宁可少翻一行页眉，也不能把合同译名改掉。
        """
        # 同一个字符串既是页眉又是正文段落时不走这条路：通道的成品是「整行替换」，
        # 拿去替换正文段落会把那一段的排版和分行一起改掉。这种行按老路走（它已经
        # 在正文的待翻集合里），什么都不用做。
        collided = {
            source
            for _identity, segment in entries
            if (source := segment.source) in body_texts
        }
        if collided:
            self._log(
                "INFO",
                f"  → 页眉页脚：{len(collided)} 行与正文内容相同，按正文的译文处理。",
            )
        lines = [
            segment.source
            for _identity, segment in entries
            if segment.source not in collided
        ]
        lines = list(dict.fromkeys(lines))
        if not lines:
            return

        plan = review_replay.current()

        def look_up(missing: list[str], pair: str) -> dict[str, str]:
            if plan is None:
                paths = self._term_file_paths or [item.path for item in self._files]
                return dict(tm_manager.lookup_batch(missing, pair, file_paths=paths) or {})
            # 写回时记录里没有当时查到什么：不查现在的记忆库，它后来可能变了。以前的任务都没有这份
            # 记录，先当没查到，按当时的请求找模型的回答，找不到就拒绝写回；没有模型可问的直接拒绝。
            # 当时整行或片段也可能命中过记忆库、没问模型：成品的页眉要核对过才能写回。
            if not plan.legacy or ask_model is None:
                plan.miss("header_memory")
            return {}

        def tm_lookup(probes: list[str]) -> dict[str, str]:
            found: dict[str, str] = {}
            for probe in probes:
                value = global_translations.get(probe)
                # 整体替换标记是「这一行的成品」，不是这段原文的译文，不能拿来拼接。
                if isinstance(value, str) and value.strip() and not is_replace_translation(value):
                    found[probe] = value
            missing = [probe for probe in probes if probe not in found]
            for pair in tm_language_pairs:
                if not missing:
                    break
                looked_up = review_replay.recall(
                    "header_memory", [missing, pair], lambda missing=missing, pair=pair: look_up(missing, pair)
                )
                for probe, value in looked_up.items():
                    if value is not None and str(value).strip():
                        found.setdefault(probe, str(value))
                missing = [probe for probe in missing if probe not in found]
            return found

        ask_model = None
        if engine_supports_chat(engine):

            def ask_model(batch: list[str]) -> list[tuple[str, str]]:
                if self._stop_event.is_set():
                    return []
                return review_replay.recall(
                    "header_lines",
                    [batch, source_lang, target_lang],
                    lambda: _run_header_footer_batch(
                        engine,
                        batch,
                        source_lang=source_lang,
                        target_lang=target_lang,
                        api_scheduler=api_scheduler,
                        error_callback=lambda message: self._log("WARNING", message),
                        should_stop=self._stop_event.is_set,
                    ),
                )

        if plan is not None and plan.legacy:
            affected = {identity for identity, segment in entries if segment.source in lines}
            for item in self._files:
                if _file_result_identity(item, self._source_root) in affected:
                    plan.unsure(item.path, headers_match)
        outcome = resolve_header_footer_lines(
            lines,
            source_lang=source_lang,
            target_lang=target_lang,
            tm_lookup=tm_lookup,
            ask_model=ask_model,
            batch_size=HEADER_FOOTER_BATCH_SIZE,
        )
        translations = outcome.translations
        global_translations.update(translations)
        self._log(
            "INFO",
            (
                f"  → 页眉页脚：{len(lines)} 行已有部分译文，其中 {outcome.model_line_count} 行已提交模型补译，"
                f"成功补译 {len(translations)} 行。"
            ),
        )

        locations_by_source: dict[str, list[tuple[str, WordSegment]]] = {}
        for identity, segment in entries:
            locations_by_source.setdefault(segment.source, []).append((identity, segment))
        for resolution in outcome.resolutions:
            if resolution.resolved and resolution.resolution != RESOLUTION_MODEL_APPEND:
                continue
            # 模型判「这一行本来就全译好了」时原样退回、也没有拒收理由——这一行没有
            # 事情要做，不是问题，不进报告。
            if not resolution.resolved and not resolution.reject_reason:
                continue
            for identity, segment in locations_by_source.get(resolution.source, []):
                if resolution.resolved:
                    # 整行成品没通过验收，退回「只把新译文接在行尾」：原行一个字没动，
                    # 但译文接的位置可能不是最顺的那处，报告里说一句。
                    problem = "页眉页脚整行改写未通过自动检查"
                    status = (
                        f"已改为将新译文追加到原行末尾，原有内容保持不变。（{resolution.reject_reason}）"
                    )
                else:
                    problem = "页眉页脚未能补上译文"
                    status = (
                        "此行已有部分译文，无法在不改动已有内容的前提下补全，已原样保留，请人工补译。"
                        + (f"（{resolution.reject_reason}）" if resolution.reject_reason else "")
                    )
                quality_issues.append(
                    {
                        "file": identity,
                        "kind": segment.kind,
                        "location": segment.location,
                        "location_label": _format_location_label(segment.location),
                        "section_path": segment.section_path or "页眉页脚",
                        "snippet": _build_source_excerpt(segment.source),
                        "problem": problem,
                        "status": status,
                        "severity": "resolved" if resolution.resolved else "needs_review",
                    }
                )

    def _run(self) -> None:
        with task_scope(should_stop=self.stop_requested):
            self._run_task()

    def _run_task(self) -> None:
        self._word_facts_session = office_parse_cache.WordFactsSession(
            protect_front_matter=self._protect_front_matter,
            revision_mode=self._revision_mode,
            should_stop=self.stop_requested,
        )
        start_ts = datetime.now()
        settings = self._settings
        source_lang = self._source_lang
        auto_source_lang = is_auto_source_lang(source_lang)
        target_lang = settings.target_lang
        lang_pair = (
            None
            if auto_source_lang
            else build_lang_pair(target_lang, source_lang=source_lang)
        )
        max_len = settings.tm.max_len
        tm_hit_count = 0
        api_call_count = 0
        file_results: list[dict] = []
        stopped_message: str | None = None
        fatal_error_message: str | None = None
        # 复核表「位置」用（core/word_positions.py）：文件标识 → 抽取时读的工作副本 / 成品。
        self._position_sources: dict[str, Path] = {}
        self._position_outputs: dict[str, Path] = {}

        try:
            # 「复核译文」写回时不用模型，不查模型设置（core.review_edit）。
            config_check = (
                check_translation_api_config(settings) if review_replay.current() is None else None
            )
            if config_check is not None and not config_check.ok:
                detail = f"（{config_check.detail}）" if config_check.detail else ""
                self._file_progress.emit_many("unstarted", "not_started")
                self._queue.put(ErrorMsg(message=f"{config_check.message}{detail}"))
                return
            # 速率与重试按「翻译参数 → Word」（core/surface_rate.py）。PDF 转 Word 翻译
            # 进来时，调用方已换成 PDF 文字那一组。
            model_config = resolve_effective_model_config(settings, ROLE_TRANSLATION)
            self._rate = resolve_surface_rate(
                settings, "word", mode=runtime_mode(model_config)
            )
            self._word_batch = self._rate.word_batch_settings()
            # 批大小按模型自适应（工作包 3b）：只管主翻译那一步，逐段恢复、改稿照旧第 1 档。
            batch_sizer = task_sizer(settings, "word", self._rate, model_config)
            # 最后一轮重译换更强的模型（细则 Q4，core.strong_retry）：配了另一个清洗模型才换。
            strong_retry = strong_retry_for(settings, log=self._log)
            # PDF 任务里几个用途可能用同一个地址、不同的密钥，这里要用文本翻译自己那把。
            with provider_key_overrides({**(current_key_overrides() or {}), **connection_key_overrides(model_config)}):
                engine_settings = engine_settings_for_rate(settings, self._rate)
                engine = self._review_engine(
                    lambda: build_role_engine(
                        engine_settings,
                        ROLE_TRANSLATION,
                        connection_ids=self._connection_chain,
                        on_switch=self._log_connection_switch,
                    )
                    if len(self._connection_chain) > 1
                    else build_engine(engine_settings)
                )
            system_prompt = get_system_prompt(
                settings,
                target_lang=target_lang,
                source_lang=source_lang if not auto_source_lang else get_default_source_lang(),
                page_key="word",
            )
            concurrency = self._rate.concurrency
            api_scheduler = (
                self._api_scheduler_override
                if not settings_runs_locally(settings)
                else None
            )
            if api_scheduler is None and not settings_runs_locally(settings):
                api_scheduler = WeightedApiScheduler(
                    concurrency,
                    normal_soft_ratio=_WORD_RECOVERY_NORMAL_SOFT_RATIO,
                    start=self._rate.concurrency_start,
                )
        except Exception as exc:
            logger.debug(f"Word 引擎初始化失败原始错误：{exc!r}")
            self._file_progress.emit_many("unstarted", "not_started")
            self._queue.put(
                ErrorMsg(
                    message="引擎初始化失败："
                    + user_facing_reason(
                        exc,
                        fallback="请在设置中检查翻译模型的连接。",
                    )
                )
            )
            return

        if not self._files:
            self._file_progress.emit_many("unstarted", "not_started")
            self._queue.put(ErrorMsg(message="未选择可翻译的 Word 文件。"))
            return

        root_for_output = self._source_root if self._source_root else self._files[0].path.parent
        word_output = settings.word_output
        custom_output_dir = (
            word_output.custom_output_dir if word_output.use_custom_output_dir else None
        )
        try:
            output_resolution = bilingual_writer.resolve_output_directory(
                root_for_output,
                custom_output_dir=custom_output_dir,
                output_mode=word_output.output_mode,
                batch_output_dir=self._batch_output_dir,
                primary_output_dir=(
                    build_word_output_dir(root_for_output, custom_output_dir)
                    if word_output.output_mode == "task_folder" and not self._batch_output_dir
                    else None
                ),
            )
            output_dir = output_resolution.output_dir
            self._output_resolution = output_resolution
        except Exception as exc:
            logger.debug(f"Word 输出目录初始化失败原始错误：{exc!r}")
            self._file_progress.emit_many("unstarted", "not_started")
            self._queue.put(
                ErrorMsg(
                    message="输出目录初始化失败："
                    + user_facing_reason(
                        exc,
                        fallback="请更换为有写入权限的输出目录后重试。",
                    )
                )
            )
            return

        if output_resolution.fallback_used:
            self._log(
                "WARN",
                "首选输出位置无法写入，已改存到桌面（位置见结果提示）。",
            )

        process_artifacts: ProcessArtifacts | None = None
        process_finished = False

        def _finish_process(status: str, *, elapsed_sec: float | None = None) -> None:
            """Keep process evidence in app data, never in the deliverable folder."""
            nonlocal process_finished
            if process_artifacts is None or process_finished:
                return
            process_finished = self._finish_process_record(
                process_artifacts,
                status,
                elapsed_sec=elapsed_sec,
                output_dir=output_dir,
                label="Word",
            )

        try:
            process_artifacts = ProcessArtifacts.create("word", output_dir, self.task_id)
            self._process_work_dir = process_artifacts.work_dir
        except Exception as exc:  # process evidence is best effort
            logger.warning("Word 过程目录创建失败，继续输出成果文件：{}", exc)
        process_work_dir = process_artifacts.work_dir if process_artifacts else Path(tempfile.gettempdir())

        def _raise_if_stopped(message: str = "任务已停止") -> None:
            if self._stop_event.is_set():
                raise TaskStopped(message)

        def _note_stop_without_discarding(message: str) -> None:
            """停止发生在「已经拿到译文」之后：记一笔停止说明，但不再抛异常。

            与 `_raise_if_stopped` 的区别是这里绝不 raise——TM 写入、恢复池收尾、
            阶段 3 写盘都要照常往下走，把停止前已经翻好的内容用掉，而不是让
            TaskStopped 把它们连着还没花的活儿一起冲掉。只记最早那一次的说明：
            后面各检查点的措辞大同小异，先到的最贴近真实触发时刻。
            """
            nonlocal stopped_message
            if self._stop_event.is_set() and stopped_message is None:
                stopped_message = message

        def _note_stop(message: str) -> None:
            """持续限流、已拿到部分译文时按「停止」收尾：记下说明（只记最早那一次）。"""
            nonlocal stopped_message
            if stopped_message is None:
                stopped_message = message

        def _on_recovery_pool(pool: _WordRecoveryPool) -> None:
            """恢复池建好就记下：出异常时下面的 finally 要收掉它的线程。"""
            nonlocal recovery_pool
            recovery_pool = pool

        self._task_logger.task_start(
            files=self._files,
            engine_name=engine.engine_name,
            target_lang=target_lang,
            keep_original_sheets=False,
            formula_display_value_backfill=False,
            enable_excel_autofit=False,
            lock_row_height=False,
            # 不传就记成 False：PDF 转 Word 固定只输出译文，日志却写「仅显示译文=False」
            output_translation_only=settings.word_output.output_translation_only,
        )
        # 只写进 app.log：路径和内部参数对排查有用，但不该出现在用户看的运行日志里。
        logger.info(f"[诊断] source_root={self._source_root} | custom_output_dir={custom_output_dir} | output_dir={output_dir}")
        self._log("INFO", f"扫描到 {len(self._files)} 个 Word 文件")
        if self._untranslated_only:
            self._log("INFO", "[补译模式] 只补未译内容：已有译文位置将保持不变。")
        if self._protect_front_matter:
            self._log(
                "INFO",
                "[前置内容保护] 已启用：每个文件从开头到第一个正文标题之前的内容"
                "（封面、目录、前言等）默认不翻译，找不到正文标题的文件不受影响。",
            )

        phase_total = 3
        file_texts: list[set[str]] = []
        file_language_preflights = {}
        tm_language_pairs: list[str] = []
        text_source_candidates: dict[str, set[str]] = {}
        coverage_plans: list = []
        global_unique_texts: set[str] = set()
        # 提前声明：停止落在阶段 2 结束之前（还没跑到下面 1571 行那次真正赋值）
        # 时，收尾阶段（写盘统计、StoppedMsg 文案）也要能安全读它，取空字典即可——
        # 这正是「没拿到译文」的语义，不需要特判。
        global_translations: dict[str, str] = {}
        segment_locations: dict[str, list[dict]] = {}
        # 走页眉页脚专用通道的行：(文件标识, 词条)。这些行不进 text_set——它们不
        # 走正常翻译，等阶段 2 的译文都定下来之后再单独解一次。
        header_channel_entries: list[tuple[str, WordSegment]] = []
        quality_issues: list[dict] = []
        unresolved_review_sources: set[str] = set()
        recovery_review_sources: set[str] = set()
        # 恢复池重试穷尽后「原文当译文」占位写进 api_translations 的段落。进度统计
        # 要把它们从「已译」里剔出去——词典里有键不等于真的翻出来了。
        identity_fallback_sources: set[str] = set()
        review_marks: dict[str, str] = {}
        process_paths: list[Path] = []
        converted_temp_paths: list[Path] = []
        preprocess_summaries: list[dict] = []
        front_matter_summaries: list[dict] = []
        word_batch_stats = WordBatchRunStats()
        # PDF「转成 Word」那几段据此把批次重试、降速次数算进 PDF 报告（core.pdf_word_route）。
        self.batch_stats = word_batch_stats
        model_source_results: dict[str, list[TranslationLanguageResult]] = {}
        model_source_results_lock = threading.Lock()
        # 模型真给了回答的段落（请求失败交回的原文不在里面），见 already_in_target_language。
        model_answered_sources: set[str] = set()
        # 模型报「本来就是目标语言」、原样返回的段落：成品体检不再把它们报成未译源文。
        already_target_sources: set[str] = set()
        recovery_pool: _WordRecoveryPool | None = None
        recovery_outcome = _WordRecoveryOutcome(
            fixed_sources=[],
            unresolved_sources=[],
            accepted_translations={},
            recovery_review_results={},
            semantic_review_results={},
            unresolved_validation_results={},
        )

        try:
            _raise_if_stopped()

            self._queue.put(StatusMsg(phase_desc=f"状态：[阶段 1/{phase_total}] 正在读取 Word 文件中的文字…"))
            t_phase1 = datetime.now()
            for index, file_item in enumerate(self._files):
                self._collect_file_texts(
                    _raise_if_stopped=_raise_if_stopped,
                    api_scheduler=api_scheduler,
                    auto_source_lang=auto_source_lang,
                    concurrency=concurrency,
                    converted_temp_paths=converted_temp_paths,
                    coverage_plans=coverage_plans,
                    engine=engine,
                    file_item=file_item,
                    file_results=file_results,
                    file_texts=file_texts,
                    front_matter_summaries=front_matter_summaries,
                    global_unique_texts=global_unique_texts,
                    header_channel_entries=header_channel_entries,
                    index=index,
                    lang_pair=lang_pair,
                    phase_total=phase_total,
                    preprocess_summaries=preprocess_summaries,
                    process_paths=process_paths,
                    quality_issues=quality_issues,
                    review_marks=review_marks,
                    segment_locations=segment_locations,
                    settings=settings,
                    source_lang=source_lang,
                    target_lang=target_lang,
                )

            self._queue.put(
                ProgressMsg(
                    phase_index=1,
                    phase_total=phase_total,
                    phase_name="读取文件",
                    step_done=len(self._files),
                    step_total=len(self._files),
                )
            )
            phase1_elapsed = (datetime.now() - t_phase1).total_seconds()
            self._log("OK", f"读取完成：全部文档合计 {len(global_unique_texts)} 处待翻译文本，相同内容仅翻译一次")
            self._task_logger.global_collected(
                total_unique=len(global_unique_texts),
                file_count=len(self._files),
                elapsed=phase1_elapsed,
            )

            smart_mode = smart_context_enabled(settings, "word")
            self._smart_mode = smart_mode
            # 「自动识别场景」的通读请求和语言识别互不依赖：先在后台发出去，和语言识别
            # 同时进行，语言识别完再取结果。
            profile_future = None
            if (self._preset_profile is None and smart_mode and global_unique_texts
                    and engine_supports_chat(engine)):
                profile_future = self._start_document_profile(
                    engine, global_unique_texts, target_lang,
                    in_order=self._reading_order(process_paths, file_texts, segment_locations),
                )
            parallel_requests = concurrency if not settings_runs_locally(settings) else 1

            if auto_source_lang:
                source_lang, system_prompt, tm_language_pairs, file_language_preflights = self._preflight_source_languages(
                    detect_workers=max(1, parallel_requests - (1 if profile_future else 0)),
                    engine=engine,
                    file_texts=file_texts,
                    settings=settings,
                    system_prompt=system_prompt,
                    target_lang=target_lang,
                    text_source_candidates=text_source_candidates,
                )
                if not self._untranslated_only:
                    # 读文件时原文语言未知、多收的只有汉字的段落，按认出的语言去掉（#283）。
                    dropped = drop_file_texts_ruled_out_after_preflight(
                        [file_item.path for file_item in self._files],
                        file_texts,
                        global_unique_texts,
                        {
                            path: result.source_langs
                            for path, result in file_language_preflights.items()
                        },
                        target_lang=target_lang,
                    )
                    if dropped:
                        self._log(
                            "INFO",
                            f"按识别出的原文语言，{dropped} 处已是目标语言的内容不再翻译。",
                        )
            else:
                tm_language_pairs = [lang_pair] if lang_pair else []

            _raise_if_stopped()

            document_profile = ""
            if self._preset_profile:
                document_profile = self._preset_profile
                system_prompt = append_profile(system_prompt, document_profile)
            elif profile_future is not None:
                # 「自动识别场景」：正式翻译前先读一遍全部文字，概括出文档说明带进每批提示词。
                self._queue.put(StatusMsg(phase_desc=f"状态：[阶段 2/{phase_total}] 正在通读文档…"))
                document_profile = wait_result(profile_future, should_stop=self.stop_requested, default="")
                system_prompt = append_profile(system_prompt, document_profile)
                _raise_if_stopped()

            self._queue.put(StatusMsg(phase_desc=f"状态：[阶段 2/{phase_total}] 正在查找记忆库中已有的译文…"))
            t_phase2 = datetime.now()
            # 统一翻译核心（工作包 5.3）：这一段由核心的「整个任务去重」走法驱动，和 Excel 同一份主流程、
            # 同一张登记表，规则按登记表的顺序跑（core/translation_core/task_flow.py）。原来的那一份在
            # 工作包 5.6 删掉了。页眉页脚专用通道是格式那边的事，核心交回之后照旧在下面做。
            core_job = TaskJob(
                shell=None,  # type: ignore[arg-type] - 下面接上
                texts=global_unique_texts,
                prompt=system_prompt,
                profile=document_profile,
                marks=review_marks,
                issues=quality_issues,
            )
            core_shell = _WordCoreShell(
                self,
                core_job,
                engine=engine,
                settings=settings,
                target_lang=target_lang,
                source_lang=source_lang,
                auto_source_lang=auto_source_lang,
                lang_pair=lang_pair,
                smart_mode=smart_mode,
                phase_total=phase_total,
                concurrency=concurrency,
                max_len=max_len,
                api_scheduler=api_scheduler,
                batch_sizer=batch_sizer,
                model_config=model_config,
                strong_retry=strong_retry,
                process_paths=process_paths,
                file_texts=file_texts,
                segment_locations=segment_locations,
                file_language_preflights=file_language_preflights,
                text_source_candidates=text_source_candidates,
                word_batch_stats=word_batch_stats,
                model_source_results=model_source_results,
                model_source_results_lock=model_source_results_lock,
                model_answered_sources=model_answered_sources,
                already_target_sources=already_target_sources,
                recovery_review_sources=recovery_review_sources,
                identity_fallback_sources=identity_fallback_sources,
                unresolved_review_sources=unresolved_review_sources,
                recovery_outcome=recovery_outcome,
                note_stop=_note_stop,
                note_stop_without_discarding=_note_stop_without_discarding,
                on_recovery_pool=_on_recovery_pool,
            )
            core_job.shell = core_shell
            try:
                # 续译记账（内部开关 resume_ledger，默认开）：记进这次的过程目录，接着翻时读上次那份。
                outer_records = self._outer_resume_records
                resume_writer, resume_replay = outer_records or resume_ledger.open_for_task(
                    getattr(self, "_process_work_dir", None),
                    kind="word",
                    surface="word",
                    target_lang=core_shell.target_lang,
                    files=self._files,
                    resume_output_dir=self._resume_output_dir,
                    log=self._log,
                )
                TaskCoreFlow(
                    core_shell,
                    mode=_word_output_mode(settings.word_output),
                    resume_writer=resume_writer,
                    resume_replay=resume_replay,
                    part_of_task=outer_records is not None,
                ).translate(core_job)
            finally:
                # 出异常时收尾那段照旧读得到：记忆库命中多少、送模型多少、恢复池的结果、已定的译文。
                tm_hit_count = core_job.tm_hit_count
                api_call_count = core_job.api_call_count
                recovery_outcome = core_shell.recovery_outcome
                global_translations = core_job.translations
            hits, misses, mixed_texts = core_job.hits, core_job.misses, core_job.mixed
            still_needs_review = core_shell.still_needs_review

            # ── 页眉页脚专用通道：放在 TM 写入之后，正文译文全部定稿之后。
            # 通道产出的是「整行成品」或「接在行尾的一小截」，两种都不是干净的
            # 原文→译文配对，不能进词库；放在写库之后，顺手也就不会被误捡。
            if header_channel_entries:
                self._resolve_header_footer_lines(
                    header_channel_entries,
                    engine=engine,
                    api_scheduler=api_scheduler,
                    tm_manager=tm_manager,
                    tm_language_pairs=tm_language_pairs or ([lang_pair] if lang_pair else []),
                    target_lang=target_lang,
                    source_lang=source_lang,
                    global_translations=global_translations,
                    body_texts=global_unique_texts,
                    quality_issues=quality_issues,
                )

            # 耗时只进 app.log 排查用，运行日志里不给用户看秒数。
            logger.info(f"Word 阶段 2 耗时 {(datetime.now() - t_phase2).total_seconds():.2f}s")
            self._log("OK", "翻译完成，开始生成文件")

            # 阶段 3 的入口闸：这里才是真正决定「有没有东西可写」的地方——
            # global_translations 到这里已经是终稿（残留修复、修复阶梯、标题
            # 归一都做完了）。停止落在更早阶段、一条译文都没拿到时
            # global_translations 仍是空字典，这里照旧整批放弃、不写空产物；
            # 只要有内容，就带着「未翻到的段落保留原文」的立场往下写，不再
            # 因为停止信号把已经到手的译文整批扔掉。
            if self._stop_event.is_set():
                if global_translations:
                    _note_stop_without_discarding(
                        "任务已停止，停止前已获得的译文将照常写入文档并存入记忆库，未完成部分保留原文。"
                    )
                else:
                    raise TaskStopped("任务已停止，未获得可写入的 Word 翻译结果。")

            plan = review_replay.current()
            if plan is not None:
                # 「复核译文」写回：段内格式标记不再请模型补，用记录里补好的（改过的按整段写）。
                plan.restore_after_marks(self)
            else:
                self._place_missing_inline_marks(engine, global_translations, target_lang=target_lang)
                recorder = review_record.current()
                if recorder is not None:
                    recorder.note_marks(self._inline_mark_engine)

            if settings.word_output.output_translation_only:
                self._queue.put(StatusMsg(phase_desc=f"状态：[阶段 3/{phase_total}] 正在生成译文 Word…"))
            else:
                self._queue.put(StatusMsg(phase_desc=f"状态：[阶段 3/{phase_total}] 正在生成双语 Word…"))
            self._file_progress.emit_many("waiting", "generate")
            self._queue.put(
                ProgressMsg(
                    phase_index=3,
                    phase_total=phase_total,
                    phase_name="生成文件",
                    step_done=0,
                    step_total=max(len(self._files), 1),
                )
            )

            t_phase3 = datetime.now()
            source_root = self._source_root if self._source_root else self._files[0].path.parent
            self._settle_rewritten_units(coverage_plans, global_translations, quality_issues)
            reserved_output_paths: set[Path] = set()
            for index, file_item in enumerate(self._files):
                # 阶段 3 进了门就不再半路丢文件：这一步不发 API、只是把已经算好的
                # global_translations 落盘，成本是本地磁盘 IO，没有理由为了「响应
                # 停止」把后面文件已经翻好的内容也扔掉。这里只在停止第一次出现在
                # 写盘过程中时补记一笔说明（不会覆盖更早的说明），不打断循环。
                self._write_file_output(
                    _note_stop_without_discarding=_note_stop_without_discarding,
                    already_target_sources=already_target_sources,
                    coverage_plans=coverage_plans,
                    engine=engine,
                    file_item=file_item,
                    file_results=file_results,
                    file_texts=file_texts,
                    front_matter_summaries=front_matter_summaries,
                    global_translations=global_translations,
                    hits=hits,
                    index=index,
                    misses=misses,
                    mixed_texts=mixed_texts,
                    output_dir=output_dir,
                    phase_total=phase_total,
                    preprocess_summaries=preprocess_summaries,
                    process_paths=process_paths,
                    process_work_dir=process_work_dir,
                    quality_issues=quality_issues,
                    reserved_output_paths=reserved_output_paths,
                    review_marks=review_marks,
                    settings=settings,
                    source_lang=source_lang,
                    source_root=source_root,
                    still_needs_review=still_needs_review,
                    target_lang=target_lang,
                    unresolved_review_sources=unresolved_review_sources,
                    word_output=word_output,
                )

            self._queue.put(
                ProgressMsg(
                    phase_index=3,
                    phase_total=phase_total,
                    phase_name="生成文件",
                    step_done=len(self._files),
                    step_total=len(self._files),
                )
            )
            # 耗时只进 app.log 排查用，运行日志里不给用户看秒数。
            logger.info(f"Word 阶段 3 耗时 {(datetime.now() - t_phase3).total_seconds():.2f}s")
            self._log("OK", "全部 Word 文件已生成")
        except TaskStopped as exc:
            stopped_message = str(exc)
        except SingleFlightCancelled:
            stopped_message = "任务已停止"
        except ApiKeyTemporarilyUnavailableError as exc:
            fatal_error_message = str(exc)
        except Exception as exc:  # noqa: BLE001 - 兜底：没有它线程会静默死亡
            # 写回阶段任何未预期的异常（doc.save 权限失败、磁盘满、第三方库崩溃）
            # 原来都会直接冲出工作线程：清理不做、终止消息不发，UI 侧的任务永远停在
            # "运行中"。这里把它降级成一次可见的失败。
            logger.exception("Word 翻译任务异常中止")
            fatal_error_message = "Word 翻译任务异常中止：" + user_facing_reason(
                exc,
                fallback="出现了未预期的问题，已生成的文件仍可使用。",
            )
        finally:
            # 复核项补上用户看得懂的位置（「3.2 节 · 第 4 段」）。要在删临时工作副本之前做：
            # 位置串是按工作副本数的。只是显示，出什么错都不影响任务结果。
            try:
                attach_word_positions(
                    quality_issues,
                    getattr(self, "_position_sources", {}),
                    getattr(self, "_position_outputs", {}),
                )
            except Exception as exc:  # noqa: BLE001 - 位置只是显示
                logger.debug(f"Word 复核位置补充失败：{exc!r}")
            # 无论走哪条路径，线程池与临时 docx 都必须被回收。
            if recovery_pool is not None:
                try:
                    recovery_pool.shutdown(cancel_futures=True)
                except Exception as exc:  # noqa: BLE001 - 清理失败不得掩盖原始结果
                    logger.warning(f"Word 恢复线程池关停失败：{exc}")
            try:
                _cleanup_converted_word_paths(converted_temp_paths, self._log)
            except Exception as exc:  # noqa: BLE001 - 同上
                logger.warning(f"Word 临时文件清理失败：{exc}")

        # 收尾同样要有兜底：结果契约的组装、报告路径、DoneMsg 构造里任何一处抛出，
        # 都不能让队列收不到终止消息——UI 只认终止消息，收不到就是永久"运行中"。
        terminal_sent = False

        def _emit_terminal(message) -> None:
            nonlocal terminal_sent
            terminal_sent = True
            if isinstance(message, StoppedMsg):
                _finish_process("cancelled", elapsed_sec=(datetime.now() - start_ts).total_seconds())
            elif isinstance(message, ErrorMsg):
                _finish_process("failed", elapsed_sec=(datetime.now() - start_ts).total_seconds())
            else:
                process_status = (
                    "needs_review"
                    if any(not bool(item.get("success")) for item in file_results)
                    or any(str(issue.get("severity") or "") == "needs_review" for issue in quality_issues)
                    else "succeeded"
                )
                _finish_process(process_status, elapsed_sec=(datetime.now() - start_ts).total_seconds())
            self._queue.put(message)

        try:
            elapsed_sec = (datetime.now() - start_ts).total_seconds()
            self._task_logger.task_end(elapsed_sec=elapsed_sec, file_results=file_results)
            report_path = None
            report_warning = ""
            if any(item.get("success") for item in file_results):
                try:
                    report_path = _write_word_quality_report(
                        output_dir=process_work_dir,
                        file_results=file_results,
                        issues=quality_issues,
                        elapsed_sec=elapsed_sec,
                        tm_hit_count=tm_hit_count,
                        api_call_count=api_call_count,
                        translate_headers_footers=self._translate_headers_footers,
                        translation_only=settings.word_output.output_translation_only,
                    )
                except Exception as exc:  # report output must not fail a usable task
                    logger.debug(f"Word 翻译质量报告写入失败原始错误：{exc!r}")
                    report_reason = user_facing_reason(
                        exc,
                        fallback="文件写入失败。",
                    )
                    self._log("WARN", f"Word 翻译质量报告写入失败：{report_reason}")
                    report_warning = (
                        f"Word 翻译质量报告未能写入：{report_reason}"
                        "已生成的翻译文件仍可使用。"
                    )

            unfinished_paragraphs: int | None = None
            if stopped_message is not None:
                unfinished_paragraphs = self._record_unfinished_after_stop(
                    file_results,
                    target_lang=target_lang,
                    source_lang=source_lang,
                )

            result_contract: dict[str, Any] = self._build_result_contract(
                file_results=file_results,
                output_dir=str(output_dir),
                elapsed_sec=elapsed_sec,
                tm_hit_count=tm_hit_count,
                api_text_count=api_call_count,
                source_lang=source_lang,
                target_lang=target_lang,
                preflights=file_language_preflights,
                file_texts=file_texts,
                quality_issues=quality_issues,
                recovery_outcome=recovery_outcome,
                word_batch_stats=word_batch_stats,
                model_source_results=model_source_results,
                stopped=stopped_message is not None,
                error_message=fatal_error_message or "",
                report_warning=report_warning,
            )

            if stopped_message is not None:
                self._file_progress.emit_many("stopped", "stopped")
                # 账记在「停止」头上：这里如实报「翻了多少、剩多少」，不管最终是
                # 提前收尾（多数场景）还是碰巧在停止生效前就把活干完了（阶段 3 不
                # 再半路弃文件之后，这种巧合确实会发生）——两种情况数字都不撒谎。
                total_texts = len(global_unique_texts)
                if unfinished_paragraphs is not None:
                    # 与续译弹窗「补 N 段」同一口径：数产物里还是原文的段落位置
                    # （core.resume_detection.count_untranslated_in_output）。以前这里按
                    # 去重后的文本条数数，同一份文件停止时说 314、重新扫描后说 337。
                    result_contract["kpi"]["unstarted_text_count"] = unfinished_paragraphs
                    if self._user_stop_requested:
                        stopped_message = (
                            "任务已停止，已翻译的内容已写入文件，"
                            + (
                                f"尚有 {unfinished_paragraphs} 段未翻译、保留原文，可继续翻译。"
                                if unfinished_paragraphs
                                else "停止前已全部翻译完成。"
                            )
                        )
                    elif unfinished_paragraphs:
                        # 不是用户按的停止（持续限流）：原因放在最前面，不能被换成
                        # 「任务已停止」——用户什么都没按，看到这句只会以为程序自己坏了。
                        stopped_message = (
                            f"{stopped_message}尚有 {unfinished_paragraphs} 段未翻译。"
                        )
                elif total_texts:
                    # 排除「原文当译文」的占位段：它们在词典里只是为了让写盘统一走
                    # 替换通道，实际没翻出来，按「保留原文待续译」计。
                    translated_texts = sum(
                        1
                        for text in global_unique_texts
                        if text in global_translations
                        and text not in identity_fallback_sources
                    )
                    untranslated_texts = max(total_texts - translated_texts, 0)
                    written_files = sum(1 for item in file_results if item.get("success"))
                    # Word 是全局批量翻译，停止时文件照样每个都写出来，
                    # unstarted_file_count 恒为 0；界面要靠段数才能说出「还剩多少」。
                    result_contract["kpi"]["unstarted_text_count"] = untranslated_texts
                    stopped_message = (
                        f"{stopped_message}"
                        f"进度：已译 {translated_texts}/{total_texts} 段，"
                        f"{untranslated_texts} 段保留原文待续译，已写入 {written_files} 个文件。"
                    )
                self._log("WARN", stopped_message)
                _emit_terminal(
                    StoppedMsg(
                        message=stopped_message,
                        output_dir=str(output_dir),
                        report_path=str(report_path) if report_path else "",
                        # 停止落在批次中途时，阶段 2 的残留体检/恢复池判定多半已经
                        # 跑完，quality_issues 里已有记录——DoneMsg 一直把这份列表
                        # 接到 issues 上，这里之前漏接，停止路径下顶层 issues 恒为
                        # 空，前端 workspace.ts 的 openIssues（读 result.issues，
                        # 不挑 task.state）看不到这批待复核。contract 里的
                        # review.items / files[*].review_items 是同一批问题的界面
                        # 形状，tasks.ts reviewRows 按「文件+位置+摘录+严重度」把
                        # 两份合并；位置键同出 segment_locations，不会双显。
                        issues=quality_issues,
                        **result_contract,
                    )
                )
                return

            if fatal_error_message is not None:
                self._file_progress.emit_many("failed", "translate")
                self._log("ERROR", fatal_error_message)
                self._task_logger.error(fatal_error_message)
                _emit_terminal(
                    ErrorMsg(
                        message=fatal_error_message,
                        output_dir=str(output_dir),
                        report_path=str(report_path) if report_path else "",
                        **result_contract,
                    )
                )
                return

            self._file_progress.emit_many("unstarted", "not_started")
            _emit_terminal(
                DoneMsg(
                    output_dir=str(output_dir),
                    file_results=file_results,
                    elapsed_sec=elapsed_sec,
                    tm_hit_count=tm_hit_count,
                    api_call_count=api_call_count,
                    issues=quality_issues,
                    report_path=str(report_path) if report_path else "",
                    **result_contract,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 终止消息必须发出去
            logger.exception("Word 翻译任务收尾失败")
            fatal_error_message = fatal_error_message or (
                "Word 翻译任务在完成阶段失败："
                + user_facing_reason(
                    exc,
                    fallback="结果摘要未能生成，已生成的翻译文件仍可使用。",
                )
            )
        finally:
            if not terminal_sent:
                _finish_process("failed", elapsed_sec=(datetime.now() - start_ts).total_seconds())
                self._queue.put(
                    ErrorMsg(
                        message=(
                            fatal_error_message
                            or "Word 翻译任务异常中止，未能生成结果摘要。"
                        ),
                        output_dir=str(output_dir),
                    )
                )

    def _translate_with_model(
        self,
        *,
        already_target_sources,
        api_call_count,
        api_scheduler,
        auto_source_lang,
        batch_sizer,
        concurrency,
        context_pack,
        engine,
        file_texts,
        hits,
        identity_fallback_sources,
        misses,
        mixed_texts,
        model_answered_sources,
        model_config,
        model_source_results,
        model_source_results_lock,
        note_stop,
        note_stop_without_discarding,
        on_recovery_pool,
        phase_total,
        quality_issues,
        recovery_outcome,
        recovery_review_sources,
        review_marks,
        segment_locations,
        settings,
        source_lang,
        strong_retry,
        system_prompt,
        target_lang,
        term_session,
        unit_order,
        unresolved_review_sources,
        word_batch_stats,
    ) -> tuple[dict[str, str], _WordRecoveryOutcome]:
        """S9：分批送模型（含规则检查、恢复池逐段重译和复查、改稿、拆半重发、限流降并发，R5.1–R5.4、
        R5.6、R5.7、R5.14、R6.3、R6.4），夹杂多种语言的那一路（R1.4、R6.6、R6.7）和未采用词条的落账
        （R5.11）。统一核心（工作包 5.3）从这里调，返回模型给的译文和恢复池的结果。

        停止说明经 ``note_stop``（持续限流）、``note_stop_without_discarding``（停止信号）交回
        ``_run``，只记最早那一次；恢复池一建好就经 ``on_recovery_pool`` 交回，出异常时由 ``_run``
        收掉它的线程。
        """
        api_translations: dict[str, str] = {}
        if not (misses or mixed_texts) or self._stop_event.is_set():
            return api_translations, recovery_outcome
        api_translation_sources = set(misses) | set(mixed_texts)
        active_translation_paths: list[str | Path] = [
            self._files[file_index].path
            for file_index, texts in enumerate(file_texts)
            if file_index < len(self._files)
            and any(text in api_translation_sources for text in texts)
        ]
        self._file_progress.emit_many(
            "active", "translate", active_translation_paths
        )
        self._queue.put(StatusMsg(phase_desc=f"状态：[阶段 2/{phase_total}] 正在翻译记忆库中没有的内容…"))

        def progress_cb(done, total):
            self._translate_progress.report("batches", done, max(api_call_count, 1))

        t0 = datetime.now()
        word_prompt = _build_word_batch_prompt(system_prompt)
        retry_prompt = _build_word_retry_prompt(system_prompt)
        retry_batch_settings = self._word_batch.model_copy(
            update={"max_paragraphs_per_batch": 1}
        )
        # 带局部格式的段落换成带标记的原文发出；没有这类段落时不包
        self._inline_mark_engine = (
            InlineMarkEngine(engine, self._marked_sources) if self._marked_sources else None
        )
        if self._inline_mark_engine is not None:
            # 超长段落 word_batching 会按句子切块发，每块也带上标记（反馈 #19）
            self._inline_mark_engine.split_long_sources(
                lambda text: _split_long_word_text(
                    text,
                    split_threshold=self._word_batch.max_chars_per_batch,
                    part_char_budget=self._word_batch.max_chars_per_batch,
                )
            )
        mark_engine = self._inline_mark_engine or engine
        # 记忆库词条包在最外层：按原文（不带格式标记）查词、核对和重译。
        term_engine = term_session.wrap(mark_engine)
        recovery_pool = _WordRecoveryPool(
            engine=term_engine,
            target_lang=target_lang,
            retry_prompt=retry_prompt,
            retry_batch_settings=retry_batch_settings,
            retry_attempts=self._word_batch.strict_retry_attempts,
            source_lang=source_lang,
            api_scheduler=api_scheduler,
            concurrency=concurrency,
            should_stop=self.stop_requested,
            # 逐段重译、复查的过程（「正在复查译文意思」「复查通过，采用译文」）PDF 转 Word
            # 时也要转进 PDF 任务日志，否则只看得到「重译未成功」，看不到后来复查采用了。
            log_callback=self._log_relayed,
            status_callback=lambda msg: self._queue.put(msg),
            progress_callback=lambda done, total: self._translate_progress.report(
                "recovery", done, total
            ),
            source_locations=segment_locations,
            defer_until_started=True,
            # 复查时带上前后几段/几格原文：单独一格「pi」离开上下文说不准是什么（反馈 #28）
            review_contexts=contexts_by_file(segment_locations),
            strong_retry=strong_retry,
        )
        on_recovery_pool(recovery_pool)
        main_drain_gate = _MainTranslationDrainGate(
            queue_count=int(bool(misses)) + int(bool(mixed_texts)),
            on_all_drained=recovery_pool.start,
        )

        def already_in_target_language(source: str, candidate: str | None) -> bool:
            # 自动识别时模型报这段就是目标语言、译文又原样返回（英译英文档里的
            # 英文段落）：不是翻译失败，不该占三轮重试再标需复核。
            # 译文跟原文不一样也算：模型报这段已经是目标语言，却又「翻」出了别的
            # 东西（本机实测里一段英文被译成了中文插进英文文档），那份译文一律不用。
            with model_source_results_lock:
                model_answered = source in model_answered_sources
            if model_answered and (
                is_same_han_spelling_in_chinese(source, candidate, target_lang)
                or is_kept_measurement(source, candidate, target_lang)
            ):
                # 「品名」「数量」中日写法相同，「62 MPa」只有数字和单位：模型原样还回来就是对的，不重翻、不标复核。
                # 只认模型真给了回答的：请求失败交回的原文不算。
                return True
            if not auto_source_lang:
                return False
            with model_source_results_lock:
                reported = list(model_source_results.get(source, ()))
            target = str(target_lang or "").strip().lower()
            return bool(reported) and all(
                str(item.source_lang or "").strip().lower() == target for item in reported
            )

        def recovery_candidate_cb(source: str, candidate: str) -> None:
            if self.stop_requested():
                return
            with model_source_results_lock:
                model_answered_sources.add(source)
            if already_in_target_language(source, candidate):
                return
            if _needs_word_translation_retry(
                source,
                candidate,
                source_lang=source_lang,
                target_lang=target_lang,
            ):
                recovery_pool.add_candidate(source, candidate)

        def model_source_result_cb(
            source: str,
            result: TranslationLanguageResult,
        ) -> None:
            if not auto_source_lang:
                return
            with model_source_results_lock:
                model_source_results.setdefault(source, []).append(result)

        logger.info(
            "Word 批次策略："
            f"每批最多 {self._word_batch.max_paragraphs_per_batch} 段，"
            f"字符预算 {self._word_batch.max_chars_per_batch}，"
            "长段按字符预算自动拆分，"
            f"临时故障重发 {self._rate.request_retry} 次，"
            f"失败严格重试 {self._word_batch.strict_retry_attempts} 轮"
        )
        # 逐批日志与 Excel、CAD 共用 core.request_log：开头一行写分几批发送，之后每批
        # 返回一行，久不返回时说明还在等几批。只有夹杂多种语言的段落时没有批次计划，
        # 照旧写一行开头。
        request_log = BatchRequestLog(
            self._log, unit="处", subject="内容", thread_name="word-translate-wait-log"
        )
        if not misses:
            self._log("INFO", f"开始翻译 {api_call_count} 处内容")
        normal_api_translations: dict[str, str] = {}
        mixed_results: dict[str, MixedLanguageResult] = {}
        mixed_stats = MixedLanguageRunStats()

        rate_limit_note = (
            "模型服务持续限流，已停止发送请求。已翻译的内容将照常写入文件，"
            "其余段落保留原文；限流解除后，可使用「继续上次翻译」补译。"
        )

        def run_normal_main_translation() -> dict[str, str]:
            # 持续限流但已拿到部分译文：按「停止」收尾，写出已翻部分、留下可续译的
            # 进度，而不是整批失败、一个文件都不写。一条都没拿到时照旧失败。
            try:
                return _run_normal_main_translation()
            except ApiKeyTemporarilyUnavailableError as exc:
                partial = getattr(exc, "partial_results", None) or {}
                if not partial or isinstance(exc, ApiCredentialRejectedError):
                    raise
                self._log("WARN", f"{exc}")
                note_stop(rate_limit_note)
                self._stop_event.set()
                return dict(partial)

        def run_mixed_main_translation() -> dict[str, MixedLanguageResult]:
            try:
                return _run_mixed_main_translation()
            except ApiKeyTemporarilyUnavailableError as exc:
                if not misses or isinstance(exc, ApiCredentialRejectedError):
                    raise
                self._log("WARN", f"{exc}")
                note_stop(rate_limit_note)
                self._stop_event.set()
                return {}

        def _run_normal_main_translation() -> dict[str, str]:
            if not misses:
                return {}
            try:
                results = _send_normal_main_translation()
            finally:
                remember_batch_tier(batch_sizer, model_config)
            # 记忆库没命中、没有夹杂多种语言的内容、也不是补译，这一轮就是整个任务
            # 的翻译请求。每一段都拆到单段仍失败、没拿到译文时整个任务失败，不再逐段
            # 重译一遍、写出一份全是原文的文件（core/nothing_translated，与 Excel 相同）。
            if (
                not hits
                and not mixed_texts
                and not self._untranslated_only
                and not self.stop_requested()
                and word_batch_stats.unit_count
                and len(word_batch_stats.failed_unit_keys) >= word_batch_stats.unit_count
            ):
                self.nothing_translated_count = len(misses)
                self.nothing_translated_reason = word_batch_stats.last_failure_reason
                raise NothingTranslatedError(
                    nothing_translated_message(len(misses), word_batch_stats.last_failure_reason)
                )
            return results

        def _send_normal_main_translation() -> dict[str, str]:
            return translate_word_texts(
                misses,
                term_engine,
                target_lang,
                word_prompt,
                self._word_batch,
                concurrency,
                progress_callback=progress_cb,
                # Batch retries and temporary single-paragraph fallbacks
                # are attempts, not final defects. Final unresolved
                # positions are reported after strict recovery below.
                error_callback=lambda msg: self._log("INFO", msg),
                should_stop=self.stop_requested,
                source_lang=source_lang,
                stats=word_batch_stats,
                api_scheduler=api_scheduler,
                request_category=API_REQUEST_CATEGORY_NORMAL,
                transient_retries=self._rate.request_retry,
                candidate_callback=recovery_candidate_cb,
                report_source_languages=auto_source_lang,
                source_result_callback=model_source_result_cb,
                drained_callback=main_drain_gate.queue_drained,
                request_callback=request_log.on_event,
                unit_order=unit_order,
                sizer=batch_sizer,
                context_pack=context_pack,
            )

        def _run_mixed_main_translation() -> dict[str, MixedLanguageResult]:
            if not mixed_texts:
                return {}
            self._queue.put(
                StatusMsg(phase_desc=f"状态：[阶段 2/{phase_total}] 正在翻译夹杂多种语言的内容…")
            )

            def mixed_progress_cb(done, total):
                self._translate_progress.report(
                    "batches",
                    min(len(misses) + done, max(api_call_count, 1)),
                    max(api_call_count, 1),
                )

            return translate_mixed_language_texts(
                mixed_texts,
                engine=engine,
                target_lang=target_lang,
                system_prompt=system_prompt,
                source_lang=source_lang,
                concurrency=concurrency,
                max_items_per_batch=self._word_batch.max_paragraphs_per_batch,
                max_chars_per_batch=max(
                    DEFAULT_MIXED_MAX_BATCH_CHARS,
                    self._word_batch.max_chars_per_batch,
                ),
                retry_attempts=self._word_batch.strict_retry_attempts,
                progress_callback=mixed_progress_cb,
                error_callback=lambda msg: self._log("WARN", msg),
                should_stop=self.stop_requested,
                api_scheduler=api_scheduler,
                request_category=API_REQUEST_CATEGORY_NORMAL,
                stats=mixed_stats,
                drained_callback=main_drain_gate.queue_drained,
                translation_only=settings.word_output.output_translation_only,
            )

        with request_log:
            if misses and mixed_texts and api_scheduler is not None:
                with ThreadPoolExecutor(max_workers=2) as main_executor:
                    normal_future = main_executor.submit(carry_meter(run_normal_main_translation))
                    mixed_future = main_executor.submit(carry_meter(run_mixed_main_translation))
                    normal_api_translations = normal_future.result()
                    mixed_results = mixed_future.result()
            else:
                normal_api_translations = run_normal_main_translation()
                mixed_results = run_mixed_main_translation()

        api_translations.update(normal_api_translations)
        logger.info(
            "Word 实际请求："
            f"{word_batch_stats.batch_count} 批，"
            f"{word_batch_stats.unit_count} 个请求片段，"
            f"长段拆分 {word_batch_stats.split_source_count} 段，"
            f"缩小重试 {word_batch_stats.retry_count} 次"
            + (
                f"，本机连接不足退避 {word_batch_stats.local_resource_retry_count} 次"
                if word_batch_stats.local_resource_retry_count
                else ""
            )
            + (
                f"，自适应降并发 {word_batch_stats.adaptive_concurrency_reductions} 次，"
                f"最低并发 {word_batch_stats.adaptive_lowest_concurrency}"
                if word_batch_stats.adaptive_concurrency_reductions
                else ""
            )
        )
        # 分几批已在开头的批次计划里写过（core.request_log），这里只补拆小重试的次数。
        if word_batch_stats.batch_count and word_batch_stats.retry_count:
            self._log(
                "INFO",
                f"共分 {word_batch_stats.batch_count} 批发送，其中 {word_batch_stats.retry_count} 次拆分为更小的批次重试。",
            )
        # 停止不再拦在这里：这一批已经付费拿到的译文（含下面 recovery_pool
        # 还没收官的那部分）要照常走完 TM 写入和阶段 3 写盘，见 fa34578 的
        # 立场——跳过只会让下次运行整批重新付费。真正决定「有没有东西可写」
        # 的检查挪到阶段 3 入口（下面 global_translations 算完之后）。
        note_stop_without_discarding("任务已停止，停止前已获得的译文将照常写入文档并存入记忆库，未完成部分保留原文。")

        if mixed_texts:
            kept_bilingual = [
                source
                for source, result in mixed_results.items()
                if result.action == MIXED_ACTION_EXISTING_BILINGUAL
            ]
            if (
                kept_bilingual
                and settings.word_output.output_translation_only
                and not self._stop_event.is_set()
            ):
                # 仅输出译文时，「中文＋外文」的段落原样留着，用户看到的就是没翻；
                # 模型还会把中文＋英文误判成中译法的「已有双语」（反馈
                # FB-20261013-UVW95F）。整段当普通段落再翻一遍，不进「已保留原内容」
                # 那条报告。原文＋译文模式照旧保留原样。
                mixed_results = {
                    source: result
                    for source, result in mixed_results.items()
                    if source not in kept_bilingual
                }
                self._log(
                    "INFO",
                    f"仅输出译文：{len(kept_bilingual)} 处已含两种语言的内容改为整体翻成目标语言。",
                )
                retranslated = translate_word_texts(
                    kept_bilingual,
                    term_engine,
                    target_lang,
                    word_prompt,
                    self._word_batch,
                    concurrency,
                    error_callback=lambda msg: self._log("INFO", msg),
                    should_stop=self.stop_requested,
                    source_lang=source_lang,
                    stats=WordBatchRunStats(),
                    api_scheduler=api_scheduler,
                    request_category=API_REQUEST_CATEGORY_NORMAL,
                    transient_retries=self._rate.request_retry,
                )
                not_translated = []
                for source in kept_bilingual:
                    translation = collapse_echoed_repeat(
                        str(retranslated.get(source) or "").strip(), source
                    )
                    if translation and translation != source.strip():
                        api_translations[source] = translation
                    elif not self._stop_event.is_set():
                        api_translations[source] = source
                        _set_review_mark(review_marks, source, MIXED_MARK_UNRESOLVED)
                        not_translated.append(source)
                _add_quality_issues(
                    quality_issues,
                    segment_locations,
                    not_translated,
                    problem="已含两种语言的段落未能翻成目标语言",
                    status="已保留原文并标记需复核。",
                    severity="needs_review",
                )
            leftover_count = sum(1 for result in mixed_results.values() if result.leftover)
            if leftover_count:
                self._log(
                    "WARN",
                    f"仅输出译文：{leftover_count} 处译文中仍夹带未翻译的外文，已标记需复核。",
                )
            _apply_mixed_language_word_results(
                mixed_results=mixed_results,
                translations=api_translations,
                quality_issues=quality_issues,
                segment_locations=segment_locations,
                review_marks=review_marks,
            )
            self._log(
                "INFO",
                (
                    f"夹杂多种语言的内容 {mixed_stats.input_count} 处："
                    f"已有双语 {mixed_stats.action_counts.get(MIXED_ACTION_EXISTING_BILINGUAL, 0)} 处，"
                    f"原文疑似有误 {mixed_stats.action_counts.get(MIXED_ACTION_FOREIGN_NOISE, 0)} 处，"
                    f"待人工确认 {mixed_stats.action_counts.get(MIXED_ACTION_UNCERTAIN, 0)} 处，"
                    f"复查后采用 {mixed_stats.semantic_accepted_count} 处"
                ),
            )

        already_target_sources.update(
            source
            for source in misses
            if already_in_target_language(source, api_translations.get(source))
        )
        for source in already_target_sources:
            api_translations[source] = source
        # 模型没报语言、或者报错了语言时的兜底：目标是拼音文字、原文里一个汉字/假名
        # 都没有，「译文」里却冒出了汉字，那一定不是要的译文。退回原文交给下面的
        # 严格重试，重试不过就照常标需复核，不会把中文塞进英文文档里。
        wrong_script = [
            source
            for source in misses
            if source not in already_target_sources
            and _translation_in_unexpected_cjk(source, api_translations.get(source), target_lang)
        ]
        for source in wrong_script:
            api_translations[source] = source
        if wrong_script:
            self._log(
                "WARN",
                f"{len(wrong_script)} 处译文不是目标语言（原文不含中文，而译文为中文），已退回原文重试。",
            )
        retry_sources = [
            source
            for source in misses
            if source not in already_target_sources
            and _needs_word_translation_retry(
                source,
                api_translations.get(source),
                source_lang=source_lang,
                target_lang=target_lang,
            )
        ]
        for source in retry_sources:
            recovery_pool.add_candidate(source, api_translations.get(source, ""))
        recovery_outcome = recovery_pool.wait_for_completion()
        # 同上：恢复池已经按 de71ab7 的规矩做到「停止也能收尾、已接受的
        # 译文照常交回」，这里不再拦停止，只补记一笔说明（若上面已经记过，
        # 这里不会覆盖）。
        note_stop_without_discarding("任务已停止，停止前已获得的译文（含自动重译补上的）将照常写入文档并存入记忆库，未完成部分保留原文。")
        api_translations.update(recovery_outcome.accepted_translations)
        # 停止时恢复池是被撤下的：cancel_futures 会把所有还没被接受的候选
        # 一律塞进 unresolved_sources，池子分不清「试完没成」和「压根没轮到」
        # （见 _build_outcome）。这批段落不能再做下面的「原文当译文」占位——
        # 那会让它们混进 global_translations：绕过阶段 3 的空产物闸（零真译
        # 文也照样写盘）、把进度数字撑大、还挨一顶「重试 N 轮仍失败」的假帽
        # 子。跳过占位，它们就和没轮到的段落一样缺席词典：写盘保留原文，
        # 进度计入「保留原文待续译」，续译时会重新排队。
        stop_withdrew_unresolved = self._stop_event.is_set()
        if stop_withdrew_unresolved:
            # 没轮到的批次在 translate_word_texts 合并结果时按「原文」补位
            # （_merge_unit_results 的缺省值），所以它们其实已经躺在词典里了。
            # 不摘掉的话，停止说明会报「已译 3000/3000 段，0 段待续译」，
            # 实际只译了三分之一——用户看到的就是一份「全部翻完」的假账。
            # 恢复池在停止后不再收候选（add_candidate 直接返回），这批段落
            # 不会出现在 unresolved_sources 里，只能按 retry_sources 摘。
            for source in retry_sources:
                if api_translations.get(source) == source:
                    api_translations.pop(source, None)
        else:
            for source in recovery_outcome.unresolved_sources:
                draft = recovery_outcome.draft_translations.get(source, "")
                if draft:
                    # 复查三轮没通过、但有过一版译文：写入最后一版并标需复核，意见进报告。
                    # 往往只差一个词，整段写回原文等于让人从零开始译（maple 2026-12-01）。
                    api_translations[source] = draft
                    continue
                api_translations[source] = source
                identity_fallback_sources.add(source)
        # 这两类都通过了复核：恢复规则认可、或语义仲裁判定与原文等义。文档里
        # 不再上底色——底色只留给真正要人工看的东西，见 _WORD_REVIEW_MARK_PRIORITY
        # 上方的说明。
        # 但它们仍然不写记忆库：接受的是"这一段可以用"，不是"这条译文可以复用"。
        recovery_review_sources.update(recovery_outcome.recovery_review_results)
        recovery_review_sources.update(recovery_outcome.semantic_review_results)
        # 复查认可的译文（含原样保留的公式、变量「xyz,」、只改了标点的「xyz，」）：
        # 成品体检里也不算「未译源文」。体检看的是写进文档的那段字，所以记译文。
        already_target_sources.update(
            translation
            for source in recovery_outcome.semantic_review_results
            if (translation := recovery_outcome.accepted_translations.get(source, "").strip())
        )
        standard_fixed_sources = [
            source
            for source in recovery_outcome.fixed_sources
            if (
                source not in recovery_outcome.recovery_review_results
                and source not in recovery_outcome.semantic_review_results
            )
        ]
        _add_quality_issues(
            quality_issues,
            segment_locations,
            standard_fixed_sources,
            problem="首次翻译未获得有效译文",
            status="已自动单独重译本段并补充译文。",
            severity="resolved",
        )
        if recovery_outcome.recovery_review_results:
            _add_quality_issues(
                quality_issues,
                segment_locations,
                list(recovery_outcome.recovery_review_results.keys()),
                problem="重译后的译文按规则自动采用",
                status=(
                    "译文主体已通过自动检查，本段已写入译文，建议检查提示的片段。"
                ),
                severity="resolved",
                validation_results=recovery_outcome.recovery_review_results,
            )
        if recovery_outcome.semantic_review_results:
            _add_quality_issues(
                quality_issues,
                segment_locations,
                list(recovery_outcome.semantic_review_results.keys()),
                problem="未通过自动检查，复查后采用",
                status=(
                    "本段译文未通过自动检查，但复查确认其意思与原文完全一致；已写入译文，"
                    "但不会保存到记忆库。"
                ),
                severity="resolved",
                validation_results=recovery_outcome.semantic_review_results,
            )
        # 停止场景同样跳过「需人工复核」标记：这些段落多半是被停止撤下的，
        # 不是重试穷尽，按失败归因是冤枉；停止说明里的「未完成部分保留原文」
        # 已经覆盖了它们。
        if recovery_outcome.unresolved_sources and not stop_withdrew_unresolved:
            unresolved_review_sources.update(recovery_outcome.unresolved_sources)
            for source in recovery_outcome.unresolved_sources:
                _set_review_mark(review_marks, source, MIXED_MARK_UNRESOLVED)
            drafted_sources = [
                source
                for source in recovery_outcome.unresolved_sources
                if source in recovery_outcome.draft_translations
            ]
            kept_source_sources = [
                source
                for source in recovery_outcome.unresolved_sources
                if source not in recovery_outcome.draft_translations
            ]
            for source in drafted_sources:
                objection = recovery_outcome.draft_objections.get(source, "")
                _add_quality_issues(
                    quality_issues,
                    segment_locations,
                    [source],
                    problem="复查未通过" + (f"：{objection}" if objection else ""),
                    status=(
                        f"已按复查意见改稿 {self._word_batch.strict_retry_attempts} "
                        "轮仍未通过；已写入最后一版译文并标出，请按上面的意见核对修改。"
                    ),
                    severity="needs_review",
                    validation_results=recovery_outcome.unresolved_validation_results,
                )
            for source in drafted_sources:
                for label in _iter_source_location_labels(source, segment_locations):
                    self._log("WARN", f"{label} 复查未通过，已写入最后一版译文，需复核")
            _add_quality_issues(
                quality_issues,
                segment_locations,
                kept_source_sources,
                problem="重译后仍未获得有效译文",
                status=(
                    f"已自动重译 {self._word_batch.strict_retry_attempts} "
                    "轮并复查，仍保留原文，需人工复核。"
                ),
                severity="needs_review",
                validation_results=recovery_outcome.unresolved_validation_results,
            )
            for source in kept_source_sources:
                for label in _iter_source_location_labels(source, segment_locations):
                    self._log("WARN", f"{label} 保留原文，需复核")
        self._mark_terms_not_applied(
            term_session,
            misses=misses,
            translations=api_translations,
            skip_sources=unresolved_review_sources | identity_fallback_sources,
            review_marks=review_marks,
            quality_issues=quality_issues,
            segment_locations=segment_locations,
            no_tm_sources=recovery_review_sources,
        )

        elapsed = (datetime.now() - t0).total_seconds()
        self._log("OK", f"模型翻译完成，共 {len(api_translations)} 处")
        self._task_logger.global_api_done(returned=len(api_translations), elapsed=elapsed)
        # TM 写入挪到了残留修复之后（见下）：在这里写会把「修复前」的
        # 带残留译文存进库，下个文档 TM 命中直接短路，残留就固化了。
        return api_translations, recovery_outcome

    def _log_relayed(self, level: str, message: str) -> None:
        """写盘前几步修正（译法统一、表格行数、页码）的说明。

        PDF「转成 Word」时，外层只转内层 Word 任务的警告和逐批请求行；这几行说的是
        译文本身改了什么，也要让用户在 PDF 任务日志里看到（本机实测之前看不到）。
        """
        self._log(level, message, relay=True)

    def _retranslate_each(
        self,
        sources: list[str],
        *,
        engine,
        prompt_for: Callable[[str], str],
        accept: Callable[[str, str], bool],
        target_lang: str,
        source_lang: str,
        api_scheduler,
        concurrency: int,
    ) -> dict[str, str]:
        """逐段单独重译（每段最多「单段重试次数」轮），返回 ``accept`` 认可、也通过译文检查的那些。"""
        batch_settings = self._word_batch.model_copy(update={"max_paragraphs_per_batch": 1})
        attempts = max(1, int(self._word_batch.strict_retry_attempts or 1))

        def retranslate(source: str) -> str | None:
            prompt = prompt_for(source)
            for _attempt in range(attempts):
                if self.stop_requested():
                    return None
                result = translate_word_texts(
                    [source],
                    engine,
                    target_lang,
                    prompt,
                    batch_settings,
                    concurrency=1,
                    should_stop=self.stop_requested,
                    source_lang=source_lang,
                    api_scheduler=api_scheduler,
                    request_category=API_REQUEST_CATEGORY_RECOVERY,
                )
                candidate = str(result.get(source) or "").strip()
                if not candidate or not accept(source, candidate):
                    continue
                if _evaluate_word_translation(
                    source, candidate, source_lang=source_lang, target_lang=target_lang, allow_recovery=True
                ).accepted:
                    return candidate
            return None

        results = map_concurrently(retranslate, sources, max_workers=max(1, int(concurrency or 1)))
        return {source: candidate for source, candidate in zip(sources, results) if candidate}

    @with_purpose("short_terms")
    def _unify_short_text_terms(
        self,
        *,
        engine,
        global_translations: dict[str, str],
        system_prompt: str,
        target_lang: str,
        source_lang: str,
        api_scheduler,
        concurrency: int,
    ) -> None:
        """一句短短的文字（标题、表头）整句又出现在别的段落里，两处译法要一致。

        本机实测：第 1 页大标题「MÉTHODOLOGIE D’INTERVENTION」译成「实施方法」，每页页脚
        「Méthodologie d’intervention – Expertise structurelle」却是「干预方法——……」。两句分在
        不同批里翻，各批互相看不到；这个词组只出现在两段文字里，够不上「统一用词」的门槛。
        这里找出译文里没用上那句短文字译法的段落，告诉模型这句已经怎么译、单独重译；重译后
        用上了的才换上，否则保持原样。
        """
        if self._stop_event.is_set():
            return
        conflicts = _short_text_term_conflicts(global_translations)
        if not conflicts:
            return
        example_source, example_target = next(iter(conflicts.values()))[0]
        self._log_relayed(
            "INFO",
            f"有 {len(conflicts)} 段与文中同一句短文字的译法不一致（例如「{example_source}」已译作"
            f"「{example_target}」），正在按同一译法单独重译这几段。",
        )
        retry_prompt = _build_word_retry_prompt(system_prompt)
        sources = list(conflicts)
        accepted = self._retranslate_each(
            sources,
            engine=engine,
            prompt_for=lambda source: _build_term_unify_prompt(retry_prompt, conflicts[source]),
            accept=lambda source, candidate: _uses_short_text_terms(
                candidate, conflicts[source], previous=global_translations.get(source, "")
            ),
            target_lang=target_lang,
            source_lang=source_lang,
            api_scheduler=api_scheduler,
            concurrency=concurrency,
        )
        global_translations.update(accepted)
        logger.info(f"Word 短文字译法统一：{len(accepted)}/{len(sources)} 段重译后用上了同一译法")
        if accepted:
            self._log_relayed("OK", f"{len(accepted)} 段已按同一译法重译。")

    @with_purpose("heading_review")
    def _review_title_terms(
        self,
        *,
        engine,
        global_translations: dict[str, str],
        segment_locations: dict[str, list[dict]],
        document_note: str,
        target_lang: str,
        source_lang: str,
        api_scheduler,
    ) -> None:
        """标题类文字里含同一个词的几句，连同译文请模型复查一次译法是否一致、有没有用错意思。

        正文不在其中：同一个词放在句子里本来会随上下文换说法（本机实测「avant intervention」
        译「进场作业前」是对的）。模型没回、回得不对，或改动没通过译文检查的，保持原样。
        """
        if self._stop_event.is_set() or not engine_supports_chat(engine):
            return
        groups = _title_term_groups(
            global_translations, segment_locations, skip=lambda source: source in self._marked_sources
        )
        if not groups:
            return
        sources: list[str] = []
        shared_words = []
        for word, members in groups.items():
            if len(set(sources) | set(members)) > _TITLE_REVIEW_MAX_TEXTS:
                continue
            sources.extend(member for member in members if member not in sources)
            shared_words.append((word, members))
        ids = {source: index + 1 for index, source in enumerate(sources)}
        self._log_relayed(
            "INFO",
            f"标题、页眉页脚：{len(sources)} 句含有相同的词，正在请模型复查这些句子的译法是否一致。",
        )
        system_prompt = _build_title_review_prompt(target_lang)
        user_payload = json.dumps(
            {
                "document_note": document_note or "",
                "source_language": source_lang,
                "target_language": target_lang,
                "shared_words": [
                    {"word": word, "ids": [ids[member] for member in members]} for word, members in shared_words
                ],
                "items": [
                    {"id": ids[source], "source": source, "translation": str(global_translations[source]).strip()}
                    for source in sources
                ],
            },
            ensure_ascii=False,
        )
        try:
            if api_scheduler is None:
                raw = engine.chat(system_prompt, user_payload)
            else:
                weight = estimate_api_request_weight([user_payload], system_prompt)
                with api_scheduler.slot(
                    weight, category=API_REQUEST_CATEGORY_RECOVERY, should_stop=self.stop_requested
                ):
                    raw = engine.chat(system_prompt, user_payload)
            payload = json.loads(strip_markdown_json(raw))
        except ApiKeyTemporarilyUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - optional review, translations stay as they are
            if self._stop_event.is_set():
                return
            logger.warning(f"Word 标题译法复查失败（保持原译文）：{exc!r}")
            self._log_relayed("WARN", "标题、页眉页脚的译法复查没有完成，保持原译文。")
            return
        changes = payload.get("changes") if isinstance(payload, dict) else None
        by_id = {index: source for source, index in ids.items()}
        changed = 0
        for item in changes if isinstance(changes, list) else ():
            if not isinstance(item, dict):
                continue
            try:
                source = by_id.get(int(item.get("id")))
            except (TypeError, ValueError):
                continue
            candidate = str(fix_translation(str(item.get("translation") or "").strip(), target_lang))
            if source is None or not _title_review_change_ok(
                source,
                str(global_translations[source]),
                candidate,
                source_lang=source_lang,
                target_lang=target_lang,
            ):
                continue
            logger.info(f"Word 标题译法复查：{source!r} {global_translations[source]!r} → {candidate!r}")
            global_translations[source] = candidate
            changed += 1
        if changed:
            self._log_relayed("OK", f"{changed} 句已改为与其他标题一致的译法。")
        else:
            self._log_relayed("INFO", "复查完成，这些句子的译法无需修改。")

    def _full_review(
        self,
        *,
        engine,
        global_translations: dict[str, str],
        unit_order,
        segment_locations: dict[str, list[dict]],
        readonly: set[str],
        skip: set[str],
        term_session,
        document_note: str,
        system_prompt: str,
        target_lang: str,
        source_lang: str,
        api_scheduler,
        concurrency: int,
        reason_lang: str,
        quality_issues: list[dict],
    ) -> None:
        """全文审校（core.full_review_step）。采用的改动写回词典，每处改动列进报告。"""
        if self._stop_event.is_set():
            return
        try:
            result = full_review_step.run_step(
                engine=engine,
                translations=global_translations,
                unit_order=unit_order,
                context_pack=getattr(self, "_context_pack", None),
                occurrences=lambda source: len(segment_locations.get(source) or ()) or 1,
                readonly=readonly,
                skip=skip | set(self._marked_sources),
                term_session=term_session,
                source_lang=source_lang,
                target_lang=target_lang,
                document_note=document_note,
                retry_prompt=_build_word_retry_prompt(system_prompt),
                api_scheduler=api_scheduler,
                should_stop=self.stop_requested,
                concurrency=concurrency,
                reason_lang=reason_lang,
                log=self._log_relayed,
            )
        except ApiKeyTemporarilyUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - review is optional; the translations stay as they are
            logger.warning(f"Word 全文审校出错（保持原译文）：{exc!r}")
            self._log_relayed("WARN", "全文审校没有完成，保持原译文。")
            return
        if result is None:
            return
        self._full_review_report = full_review_step.report(
            result,
            location=lambda source: next(
                (str(entry.get("location_label") or entry.get("location") or "")
                 for entry in segment_locations.get(source) or ()),
                "",
            ),
        )
        if result.too_many_changes:
            self._log_relayed("WARN", "全文审校改动偏多，建议抽查报告里列出的改动。")

    def _realign_cell_lines(
        self,
        *,
        engine,
        judge_engine,
        global_translations: dict[str, str],
        segment_locations: dict[str, list[dict]],
        review_marks: dict[str, str],
        system_prompt: str,
        target_lang: str,
        source_lang: str,
        api_scheduler,
        concurrency: int,
        translation_only: bool,
    ) -> None:
        """表格里译文行数与原文段数对不上的格子：先单独重译、要求一行对一段；仍对不上的，
        把原文和译文交给模型复查意思是否一致。

        只输出译文时，单元格按「译文一行写回一段」替换（见 word_document._replace_cell_text）。
        PDF 转来的表格里常见两条「•」挤在一段里，模型顺手拆成两行，行数一多就对不上，
        以前写回只能整格保留原文、译文追加在下面，这一格就成了双语。

        1. 按「单段重试次数」重译，行数对上、译文也通过检查的换上；
        2. 仍对不上的复查：意思一致（只是分行不同）的，整格写译文（记进 _layout_only_cells）；
        3. 判定不一致或拿不准的，才保留原文、追加译文，并标「保留原文复核」底色、写进报告。

        双语输出不按行替换，不需要这一步。
        """
        if not translation_only or self._stop_event.is_set():
            return
        pending = _cell_line_mismatches(global_translations, segment_locations)
        if not pending:
            return
        self._log_relayed("INFO", f"有 {len(pending)} 格表格译文的行数与原文不一致，正在单独重译这几格，要求逐行对应。")
        retry_prompt = _build_word_retry_prompt(system_prompt)
        accepted = self._retranslate_each(
            pending,
            engine=engine,
            prompt_for=lambda source: _build_cell_lines_retry_prompt(retry_prompt, len(_nonblank_lines(source))),
            accept=_cell_lines_match,
            target_lang=target_lang,
            source_lang=source_lang,
            api_scheduler=api_scheduler,
            concurrency=concurrency,
        )
        global_translations.update(accepted)
        fixed = len(accepted)
        logger.info(f"Word 表格行数对齐：{fixed}/{len(pending)} 格重译后逐行对上")
        unfixed = [source for source in pending if source not in accepted]
        if not unfixed:
            self._log_relayed("OK", f"{fixed} 格表格译文已重译，行数与原文一致。")
            return

        can_judge = engine_supports_chat(judge_engine) and not self._stop_event.is_set()
        # 一起复查，每批最多 10 格（core/translation_review，与其它模式共用）。
        ids = {source: str(index + 1) for index, source in enumerate(unfixed)}
        judged = (
            review_translations(
                judge_engine,
                [
                    ReviewItem(
                        ids[source],
                        source,
                        _candidate_validation_text(global_translations.get(source, "")),
                        "表格单元格译文的行数和原文的段数不一致；只是分行不同、内容完整的不算错",
                    )
                    for source in unfixed
                ],
                source_lang=source_lang,
                target_lang=target_lang,
                api_scheduler=api_scheduler,
                should_stop=self.stop_requested,
                error_callback=lambda message: self._log("INFO", message),
                context_label="Word 表格行数复查",
                concurrency=concurrency,
                document_note=prompt_v2.brief_of(system_prompt),
            )
            if can_judge
            else {}
        )
        verdicts = [judged[ids[source]] for source in unfixed] if judged else []
        same_meaning = [source for source, verdict in zip(unfixed, verdicts) if verdict.equivalent]
        self._layout_only_cells.update(same_meaning)
        kept = [source for source in unfixed if source not in self._layout_only_cells]
        for source in kept:
            _set_review_mark(review_marks, source, MIXED_MARK_UNRESOLVED)
        logger.info(
            f"Word 表格行数对齐：复查 {len(verdicts)} 格，意思一致 {len(same_meaning)} 格，"
            f"保留原文 {len(kept)} 格"
        )
        message = f"{len(pending)} 格表格译文的行数与原文不一致：{fixed} 格重译后已对齐"
        if same_meaning:
            message += f"，{len(same_meaning)} 格经复查意思一致、只是分行不同，整格写入译文"
        if kept:
            message += f"，{len(kept)} 格保留原文并在下方附上译文，已标出底色并列入报告待复核"
        self._log_relayed("WARN" if kept else "OK", message + "。")

    def _place_missing_inline_marks(self, engine, global_translations: dict[str, str], *, target_lang: str = "") -> None:
        """带局部格式的段落里，定稿译文还没有对得上的带标记版本的（记忆库套用、夹杂多种
        语言、模型弄丢标记、复查改过），让模型只补标记：译文文字不动，缺的标记按分句分组、
        每组几个，放不进去的按「单段重试次数」重试（反馈 #19）。试满仍放不进去的公式放到
        所在那一句的句末，写回时标黄加批注；文字对不上定稿的按整段写法写回。"""
        if not self._marked_sources or self._stop_event.is_set():
            return
        if self._inline_mark_engine is None:
            self._inline_mark_engine = InlineMarkEngine(engine, self._marked_sources)
        mark_engine = self._inline_mark_engine
        known = mark_engine.marked_translations

        def join_for(source: str):
            pieces = [piece for piece, _marked_piece in mark_engine.parts.get(source, ())]
            return partial(_join_translated_parts, target_lang=target_lang, source=source, source_parts=pieces)

        items = []
        hints: dict[str, dict[int, str]] = {}
        assembled = 0
        split_pending: dict[str, tuple[str, str]] = {}  # 超长段落：先一块一块补标记，补完再拼
        split_origins: dict[str, str] = {}
        for source, marked in self._marked_sources.items():
            value = global_translations.get(source)
            if not value:
                continue
            translation = extract_replace_translation(value) if is_replace_translation(value) else value
            translation = str(translation).strip()
            if not translation or translation == source:
                continue
            if source not in known and source in mark_engine.parts:
                # 超长段落切块翻的：各块带标记的译文拼回整段
                joined = mark_engine.assemble_parts(source, join_for(source))
                if joined is not None and same_text(unmark(joined[1], joined[0], source), translation):
                    known[source] = joined
                    assembled += 1
                else:
                    missing = mark_engine.parts_to_place(source, translation, join_for(source))
                    if missing:
                        split_pending[source] = (marked, translation)
                        items.extend(missing)
                        hints.update((piece, self._slot_hints.get(source, {})) for piece, _m, _t in missing)
                        continue
                    split_origins[source] = "parts_edited"
            entry = known.get(source)
            if entry is not None and same_text(unmark(entry[1], entry[0], source), translation):
                continue
            items.append((source, marked, translation))
            hints[source] = self._slot_hints.get(source, {})
        if assembled:
            logger.info(f"Word 段内格式：超长段落切块翻译后按标记拼回 {assembled} 处")
        if not items:
            return
        reasons: dict[str, str] = {}
        flags: dict[str, list[tuple[int, int, int]]] = {}
        stats: dict[str, int] = {}
        # 每组最多几个公式按「翻译参数 → Word → 每批最多公式数」，一组一次请求：本机用真模型
        # 对比过（反馈 #19，gpt-6-luna，267 个公式），几组打包成一次请求时放准的少了、也更慢
        group_size = max(1, int(getattr(self._rate, "formula_batch", 0) or PLACE_MARKS_GROUP))
        request_marks = group_size
        placed = place_marks(
            engine,
            items,
            should_stop=self.stop_requested,
            log=lambda message: logger.info(message),
            reasons=reasons,
            seeds={source: entry[1] for source, entry in mark_engine.partial_translations.items()},
            hints=hints,
            retries=self._word_batch.strict_retry_attempts,
            group_size=group_size,
            request_marks=request_marks,
            concurrency=max(1, int(getattr(self._rate, "concurrency", 1) or 1)),
            flags=flags,
            stats=stats,
            restore_lost=True,
        )
        known.update(placed)
        # 模型弄丢的公式（占位符本身就是那几个字）补回来了：定稿也换成补回的这一版，写回时才用得上
        restored = 0
        for source, (marked, final) in placed.items():
            value = global_translations.get(source)
            if not value:
                continue
            plain = unmark(final, marked, source)
            current = extract_replace_translation(value) if is_replace_translation(value) else value
            if not same_text(plain, str(current).strip()):
                global_translations[source] = (REPLACE_TRANSLATION_PREFIX + plain) if is_replace_translation(value) \
                    else plain
                restored += 1
        if restored:
            logger.info(f"Word 段内格式：模型弄丢、补回原处的公式 {restored} 段")
        logger.info(
            f"Word 段内格式：补标记 {len(placed)}/{len(items)} 处（每组最多 {group_size} 个、每次请求最多 "
            f"{request_marks} 个；请求 {stats.get('requests', 0)} 次，共 {stats.get('groups', 0)} 组：首次放好 "
            f"{stats.get('first', 0)}，重试放好 {stats.get('retried', 0)}，拆开放好 {stats.get('split', 0)}；"
            f"放到句末待核对的公式 {stats.get('settled', 0)} 个，去掉的格式标记 {stats.get('dropped', 0)} 对）"
        )
        # 超长段落缺的块补上了（补上的块已记进 known），整段再拼一次
        late = 0
        for source, (marked, translation) in split_pending.items():
            joined = mark_engine.assemble_parts(source, join_for(source), flags=flags)
            if joined is not None and same_text(unmark(joined[1], joined[0], source), translation):
                known[source] = joined
                late += 1
            else:
                split_origins[source] = "parts_lost"
        if split_pending:
            logger.info(f"Word 段内格式：超长段落按块补标记后拼回 {late}/{len(split_pending)} 处")
        pieces = {piece for parts in mark_engine.parts.values() for piece, _marked_piece in parts}
        self._formula_flags.update((source, spans) for source, spans in flags.items() if source not in pieces)
        failed = [
            (source, marked) for source, marked, _translation in items
            if source not in known and source not in pieces
        ]
        failed += [(source, marked) for source, (marked, _translation) in split_pending.items() if source not in known]
        if failed:
            _log_unplaced_marks(failed, {**mark_engine.outcomes, **split_origins}, reasons)

    def _context_skips_tm(self, source: str) -> bool:
        """带了前后文翻的、原文里有指代词的不自动存进记忆库（细则 6.2 最后一行）。"""
        pack = getattr(self, "_context_pack", None)
        return pack is not None and pack.level > 0 and has_anaphora(source)

    def _reading_order(self, process_paths, file_texts, segment_locations):
        """写文档说明时按文档里的先后读（抽取时先正文后表格）；真要用（第二版提示词）时才在调用处读一遍结构。"""
        paths, texts, locations = list(process_paths), [set(item) for item in file_texts], dict(segment_locations)

        def read() -> list[str]:
            order = self._build_unit_order(process_paths=paths, file_texts=texts, segment_locations=locations)
            return [text for text, _place in order.entries()]

        return read

    def _build_unit_order(
        self,
        *,
        process_paths: list[Path],
        file_texts: list,
        segment_locations: dict[str, list[dict]],
        context_pack=None,
    ):
        """有序组批（工作包 2a）：整个任务的先后表。读不出结构的文件按读出的先后，不影响翻译。

        ``context_pack``（工作包 3a）：同一遍读结构时登记标题路径和表头。
        """
        files = []
        for index, file_item in enumerate(self._files):
            texts = file_texts[index] if index < len(file_texts) else set()
            path = process_paths[index] if index < len(process_paths) else None
            if path is None or not texts:
                files.append((file_item.path, (), {}))
                continue
            identity = _file_result_identity(file_item, self._source_root)
            locations: dict[str, list[tuple[str, str]]] = {}
            ordered: list[str] = []
            # segment_locations 按读出的先后插入：同一文件里先读到的排前面。
            for source, entries in segment_locations.items():
                if source not in texts:
                    continue
                mine = [
                    (str(entry.get("location") or ""), str(entry.get("kind") or ""))
                    for entry in entries
                    if entry.get("file") == identity
                ]
                if mine:
                    locations[source] = mine
                    ordered.append(source)
            seen = set(ordered)
            ordered.extend(sorted(text for text in texts if text not in seen))
            files.append((path, ordered, locations))
        return build_word_unit_order(files, pack=context_pack)

    def _collect_file_texts(
        self,
        *,
        _raise_if_stopped,
        api_scheduler,
        auto_source_lang,
        concurrency,
        converted_temp_paths,
        coverage_plans,
        engine,
        file_item,
        file_results,
        file_texts,
        front_matter_summaries,
        global_unique_texts,
        header_channel_entries,
        index,
        lang_pair,
        phase_total,
        preprocess_summaries,
        process_paths,
        quality_issues,
        review_marks,
        segment_locations,
        settings,
        source_lang,
        target_lang,
    ) -> None:
        """阶段 1 的一个文件：读取并预处理 Word，提取待译文本，汇入全局去重表与页眉页脚通道。"""
        _raise_if_stopped()
        self._file_progress.emit(file_item.path, "active", "extract")
        self._queue.put(
            ProgressMsg(
                phase_index=1,
                phase_total=phase_total,
                phase_name="读取文件",
                step_done=index,
                step_total=len(self._files),
            )
        )
        self._log("INFO", f"读取文件：{file_item.name}（{index + 1}/{len(self._files)}）")
        try:
            t0 = datetime.now()
            prepared = None
            self._side_digests[str(file_item.path)] = side_digest(file_item.path)
            resumed_coverage_plan = None
            # 自动识别时补译计划在识别语言之前就要建：原文语言未知就按未知判，
            # 不假定是中文（#283，见 translation_coverage.looks_like_source_text）。
            resume_source_lang = source_lang
            resumed_path = (
                self._resolve_resume_process_path(file_item, target_lang=target_lang, source_lang=source_lang)
                if self._untranslated_only
                else None
            )
            chain = continued_from(file_item.path, resumed_path) if resumed_path is not None else {}
            if resumed_path is not None:
                try:
                    resumed_coverage_plan = build_word_coverage_plan(
                        resumed_path,
                        target_lang=target_lang,
                        source_lang=resume_source_lang,
                        protect_front_matter=self._protect_front_matter,
                        revision_mode=self._revision_mode,
                    )
                except Exception as exc:
                    # 底稿建不出补译计划（结构对不上、已损坏之类）——退回按源
                    # 文件正常处理，不能让一个用不了的底稿拖累整份文件翻译失败。
                    logger.debug(f"续译底稿建计划失败原始错误 {file_item.name}：{exc!r}")
                    self._log(
                        "WARNING",
                        (
                            f"{file_item.name}：无法基于上次的结果补译，本次将从头完整翻译："
                            + user_facing_reason(exc, fallback="无法读取上次的翻译结果。")
                        ),
                    )
                    resumed_path = None
            if resumed_path is not None and output_may_miss_text(
                resumed_path, translate_revisions=self._revision_mode == REVISION_MODE_TRANSLATE
            ):
                # 外壳、移动修订里的字以前没翻到，从成品上又看不出来，不能拿来当底稿。
                self._log(
                    "WARNING",
                    f"继续上次翻译：{file_item.name} 上次的结果是旧版本翻译的，原文里有智能标记、内容控件、超链接等标签，"
                    "标签里的字（常见的是日期、尺寸、地名）当时没有翻译，译文可能缺字。"
                    "本次将完整翻译（已翻译的内容将尽量直接从记忆库调用）。",
                )
                resumed_path = None
                resumed_coverage_plan = None
            if resumed_path is not None:
                # 底稿资格核查：补译计划只看底稿——源文件在上次翻译后新增的
                # 段落不在底稿里，硬换底稿会把它静默丢掉（不翻译也不进产物）。
                # 无法核对（如尚未转换的 .doc）也要从当前源文件开始。
                missing = baseline_missing_source_texts(
                    file_item.path,
                    resumed_path,
                    surface="word",
                    target_lang=target_lang,
                    source_lang=resume_source_lang,
                    baseline_plan=resumed_coverage_plan,
                )
                if missing is None or missing:
                    self._log(
                        "WARNING",
                        (
                            f"继续上次翻译：{file_item.name} 的源文件{baseline_rejection_reason(missing)}，"
                            "无法在上次结果的基础上补译，"
                            "本次将完整翻译（已翻译的内容将尽量直接从记忆库调用）。"
                        ),
                    )
                    resumed_path = None
                    resumed_coverage_plan = None
            if resumed_path is not None:
                process_path = resumed_path
                self._continued_from[str(file_item.path)] = chain
                self._log(
                    "INFO",
                    f"  → [继续上次翻译] {file_item.name}：在上次翻译结果的基础上补译，本次仅补译未翻译的内容。",
                )
            else:
                self._queue.put(
                    StatusMsg(
                        phase_desc=(
                            f"状态：[阶段 1/{phase_total}] 正在准备 Word 文档："
                            f"{file_item.name}"
                        )
                    )
                )
                prepared = _prepare_word_source_for_translation(
                    file_item.path,
                    use_native_preprocessing=(
                        settings.word_conversion.use_native_preprocessing
                    ),
                    allow_doc_fallback=self._allow_doc_fallback,
                    protect_front_matter=self._protect_front_matter,
                    should_stop=self.stop_requested,
                )
                process_path = prepared.path
                converted_temp_paths.extend(prepared.temp_paths)
                for fallback_message in prepared.fallback_messages:
                    self._log("INFO", f"{file_item.name}：{fallback_message}，已继续尝试下一处理方式。")
                logger.info(
                    f"Word 预处理完成 {file_item.name}，"
                    f"使用 {prepared.method}，"
                    f"自动编号 {prepared.labels_seen} 段，"
                    f"物化 {prepared.labels_prepended} 段，"
                    f"耗时 {(datetime.now() - t0).total_seconds():.2f}s"
                )
                kept_count = getattr(prepared, "numbering_kept", 0)
                if prepared.labels_prepended:
                    prepare_message = (
                        f"{file_item.name} 准备完成：自动编号 {kept_count} 段，成品里保留为自动编号；"
                        f"和封面目录共用的 {prepared.labels_prepended} 段编号已转成文字"
                    )
                elif kept_count:
                    prepare_message = f"{file_item.name} 准备完成：自动编号 {kept_count} 段，成品里保留为自动编号"
                else:
                    prepare_message = f"{file_item.name} 准备完成"
                self._log("INFO", prepare_message)
            process_paths.append(process_path)
            # 写盘那一步的文件标识按「源目录或第一个文件所在目录」算，抽取这一步按 self._source_root；
            # 没给源目录时两者不同，两种写法都登记。
            for position_root in (self._source_root, self._files[0].path.parent if self._files else None):
                self._position_sources[_file_result_identity(file_item, position_root)] = Path(process_path)

            word_session = self._word_facts_session
            shared_doc = None
            if not self._untranslated_only:
                word_session.prepare_file(
                    process_path,
                    build_facts=lambda p=process_path: word_document.build_word_parse_facts(
                        p,
                        protect_front_matter=self._protect_front_matter,
                        revision_mode=self._revision_mode,
                    ),
                )
                hidden_content = word_session.from_facts(
                    process_path,
                    word_document.word_hidden_content_from_facts,
                    fallback=lambda p=process_path: detect_hidden_word_content(p),
                )
            else:
                shared_doc = word_session.open_shared_doc(
                    process_path,
                    open_doc=lambda p=process_path: unwrap_wrapper_tags(Document(str(p))),
                    read_templates=collect_numbering_templates,
                )
                hidden_content = (
                    word_document.detect_hidden_word_content(process_path, _doc=shared_doc)
                    if shared_doc is not None
                    else detect_hidden_word_content(process_path)
                )
            if self._translate_headers_footers:
                hidden_content = hidden_content.with_headers()
            if hidden_content.found:
                # 真正没翻的只剩还显示着提示文字的、整段绑定文档属性的内容控件，和带注音的字。其余内容控件和
                # 未接受的修订已经纳入翻译（见 core/word_revisions.py），不再从这里报警。
                self._log(
                    "WARN",
                    (
                        f"  → [未翻译内容] {file_item.name}：检测到"
                        f"{hidden_content.describe()}，"
                        "这些内容不在本次翻译范围内，输出文档中会保持原文。"
                        f"建议：{hidden_content.advice()}。"
                    ),
                )
                quality_issues.append(
                    {
                        "file": _file_result_identity(file_item, self._source_root),
                        "kind": "hidden_content",
                        "location": "document",
                        "location_label": "整篇文档",
                        "section_path": "正文",
                        "snippet": "",
                        "problem": f"存在无法读取的内容（{hidden_content.describe()}）",
                        "status": (
                            "这些内容位于内容控件或注音里，"
                            "未参与翻译，输出文档中保持原文。"
                        ),
                        "severity": "info",
                    }
                )
            if hidden_content.has_toc:
                # 自动目录不是漏译，是设计如此：目录是域，内容由 Word 按标题现生成，
                # 翻译出来的字一按 F9 就被覆盖。之前它跟真正的漏译走同一条路，
                # 一份正常文档因此在界面上写着「需复核 1」——一件不需要修的事
                # 被报成了缺陷。现在只留一句告诉用户去刷新的提示。
                self._log(
                    "INFO",
                    (
                        f"  → [自动目录] {file_item.name}：检测到自动目录 "
                        f"{hidden_content.toc_control_count} 处，目录由 Word 的域生成，"
                        "不参与翻译。请在 Word 里选中目录、按 F9 并选「更新整个目录」，"
                        "目录会按译文标题重新生成。"
                    ),
                )
                quality_issues.append(
                    {
                        "file": _file_result_identity(file_item, self._source_root),
                        "kind": "toc_field",
                        "location": "document",
                        "location_label": "整篇文档",
                        "section_path": "目录",
                        "snippet": "",
                        "problem": "自动目录未参与翻译",
                        "status": (
                            "目录由 Word 的域自动生成，更新域后译文将被覆盖，因此不参与翻译。"
                            "请在 Word 中选中目录，按 F9 并选择「更新整个目录」，"
                            "目录将按译文标题重新生成。"
                        ),
                        "severity": "info",
                    }
                )
            preprocess_summaries.append(
                {
                    "hidden_content": hidden_content.as_dict(),
                    "method": (
                        prepared.method if prepared is not None else "resume_previous_output"
                    ),
                    "labels_seen": prepared.labels_seen if prepared is not None else 0,
                    "labels_prepended": (
                        prepared.labels_prepended if prepared is not None else 0
                    ),
                    "conversion_method": (
                        prepared.conversion_method if prepared is not None else None
                    ),
                    "conversion_fidelity": (
                        prepared.conversion_fidelity if prepared is not None else None
                    ),
                    "conversion_fallback_messages": (
                        list(prepared.fallback_messages) if prepared is not None else []
                    ),
                    "numbering_method": (
                        prepared.numbering_method if prepared is not None else None
                    ),
                    "numbering_fallback_messages": (
                        list(prepared.numbering_fallback_messages)
                        if prepared is not None
                        else []
                    ),
                }
            )
            if self._untranslated_only:
                coverage_plan = (
                    resumed_coverage_plan
                    if resumed_coverage_plan is not None
                    else build_word_coverage_plan(
                        process_path,
                        target_lang=target_lang,
                        source_lang=resume_source_lang,
                        protect_front_matter=self._protect_front_matter,
                        revision_mode=self._revision_mode,
                    )
                )
                self._arbitrate_coverage_pairs(
                    coverage_plan,
                    engine=engine,
                    api_scheduler=api_scheduler,
                    target_lang=target_lang,
                    source_lang=source_lang,
                    lang_pair=lang_pair,
                    concurrency=concurrency,
                    file_name=file_item.name,
                    file_identity=_file_result_identity(
                        file_item, self._source_root
                    ),
                    quality_issues=quality_issues,
                    review_marks=review_marks,
                    resumed=(
                        resumed_path is not None
                        and not self._settings.word_output.output_translation_only
                    ),
                )
                coverage_plans.append(coverage_plan)
                _remember_coverage_unit_locations(
                    segment_locations,
                    _file_result_identity(file_item, self._source_root),
                    coverage_plan.source_units,
                )
                for source, (marked, hints) in coverage_marked_sources(shared_doc or process_path, coverage_plan).items():
                    self._marked_sources.setdefault(source, marked)
                    if hints:
                        self._slot_hints.setdefault(source, hints)
                text_set = set(coverage_plan.source_texts)
                # 覆盖率计划只看正文和表格，页眉页脚要单独取一次才能一起补译。
                if self._translate_headers_footers:
                    if shared_doc is not None:
                        header_segments = word_document.extract_word_header_footer_segments(
                            process_path,
                            target_lang=target_lang,
                            source_lang=source_lang,
                            revision_mode=self._revision_mode,
                            _doc=shared_doc,
                        )
                    else:
                        header_segments = extract_word_header_footer_segments(
                            process_path,
                            target_lang=target_lang,
                            source_lang=source_lang,
                            revision_mode=self._revision_mode,
                        )
                    _remember_segment_locations(
                        segment_locations,
                        _file_result_identity(file_item, self._source_root),
                        header_segments,
                    )
                    text_set.update(
                        self._split_header_channel_lines(
                            header_segments,
                            identity=_file_result_identity(
                                file_item, self._source_root
                            ),
                            source_lang=source_lang if not auto_source_lang else "",
                            entries=header_channel_entries,
                        )
                    )
                # 文本框、脚注/尾注和未接受的修订也不在覆盖率计划里，同样单独取一次。
                if shared_doc is not None:
                    story_segments = word_document.extract_word_story_segments(
                        process_path,
                        target_lang=target_lang,
                        source_lang=source_lang,
                        revision_mode=self._revision_mode,
                        protect_front_matter=self._protect_front_matter,
                        include_headers_footers=self._translate_headers_footers,
                        _doc=shared_doc,
                    )
                else:
                    story_segments = extract_word_story_segments(
                        process_path,
                        target_lang=target_lang,
                        source_lang=source_lang,
                        revision_mode=self._revision_mode,
                        protect_front_matter=self._protect_front_matter,
                        include_headers_footers=self._translate_headers_footers,
                    )
                _remember_segment_locations(
                    segment_locations,
                    _file_result_identity(file_item, self._source_root),
                    story_segments,
                )
                text_set.update(segment.source for segment in story_segments)
                summary = coverage_plan.summary
                self._log(
                    "INFO",
                    (
                        "  → 补译识别："
                        f"待补 {summary.get('source_only', 0)}，"
                        f"已覆盖 {summary.get('covered', 0)}，"
                        f"不确定跳过 {summary.get('ambiguous', 0)}"
                    ),
                )
                self._log_ignored_coverage_units(
                    file_item.name, coverage_plan.units
                )
                front_matter_summaries.append(
                    _front_matter_report(
                        coverage_plan.front_matter,
                        requested=self._protect_front_matter,
                    )
                )
                self._log_front_matter_boundary(file_item.name, coverage_plan.front_matter)
            else:
                segments = word_session.from_facts(
                    process_path,
                    lambda facts, p=process_path: word_document.word_segments_from_facts(
                        facts,
                        target_lang=target_lang,
                        source_lang=source_lang,
                        include_headers_footers=self._translate_headers_footers,
                        revision_mode=self._revision_mode,
                        log_new_charts_name=Path(p).name,
                    ),
                    fallback=lambda p=process_path: extract_word_segments(
                        p,
                        target_lang=target_lang,
                        source_lang=source_lang,
                        protect_front_matter=self._protect_front_matter,
                        include_headers_footers=self._translate_headers_footers,
                        revision_mode=self._revision_mode,
                    ),
                )
                coverage_plans.append(None)
                for segment in segments:
                    if segment.marked_source:
                        self._marked_sources.setdefault(segment.source, segment.marked_source)
                        if segment.slot_hints:
                            self._slot_hints.setdefault(segment.source, dict(segment.slot_hints))
                _remember_segment_locations(
                    segment_locations,
                    _file_result_identity(file_item, self._source_root),
                    segments,
                )
                # 全译模式的页眉页脚同样分流：这种行整条重翻一遍，接在后面的
                # 译文会把合同上签的那个译名重写一遍（而且页眉高度是固定的，
                # 白接一段没必要的字）。走专用通道只补缺的那截。
                text_set = self._split_header_channel_lines(
                    segments,
                    identity=_file_result_identity(file_item, self._source_root),
                    source_lang=source_lang if not auto_source_lang else "",
                    entries=header_channel_entries,
                )
                # extract_word_segments 只返回抽取好的词条，不携带边界信息；
                # 全文翻译模式下要单独查一次正文边界才能把保护结果上报给前端，
                # 这与补译模式下 coverage_plan.front_matter 已经"顺手"带出来不同。
                front_matter = (
                    word_session.from_facts(
                        process_path,
                        word_document.word_front_matter_from_facts,
                        fallback=lambda p=process_path: find_word_front_matter_boundary_for_path(p),
                    )
                    if self._protect_front_matter
                    else WordFrontMatterBoundary(body_start_index=None)
                )
                front_matter_summaries.append(
                    _front_matter_report(
                        front_matter,
                        requested=self._protect_front_matter,
                    )
                )
                self._log_front_matter_boundary(file_item.name, front_matter)
            file_texts.append(text_set)
            global_unique_texts.update(text_set)
            elapsed = (datetime.now() - t0).total_seconds()
            self._log("INFO", f"  → {file_item.name}：{len(text_set)} 处待翻译段落位置")
            self._task_logger.file_collected(file_item.name, len(text_set), elapsed)
            self._file_progress.emit(file_item.path, "waiting", "translate")
        except SingleFlightCancelled:
            raise TaskStopped("任务已停止") from None
        except Exception as exc:
            if len(process_paths) < index + 1:
                process_paths.append(file_item.path)
            if len(preprocess_summaries) < index + 1:
                preprocess_summaries.append({})
            if len(coverage_plans) < index + 1:
                coverage_plans.append(None)
            if len(front_matter_summaries) < index + 1:
                front_matter_summaries.append({})
            file_texts.append(set())
            logger.debug(f"Word 文件读取失败 {file_item.name} 原始错误：{exc!r}")
            read_reason = user_facing_reason(
                exc,
                fallback="无法打开此文件，可能已损坏或设置了打开密码。",
            )
            self._log("ERROR", f"Word 文件读取失败 {file_item.name}: {read_reason}")
            self._task_logger.file_error(
                file_item.name,
                f"Word 文件读取失败: {read_reason}",
            )
            file_results.append(
                {
                    "name": file_item.name,
                    "source_path": str(file_item.path),
                    "success": False,
                    "error": f"Word 文件读取失败: {read_reason}",
                }
            )
            self._file_progress.emit(
                file_item.path, "failed", "extract",
                result={"error": f"Word 文件读取失败: {read_reason}"},
            )

    def _preflight_source_languages(
        self,
        *,
        engine,
        file_texts,
        settings,
        system_prompt,
        target_lang,
        text_source_candidates,
        detect_workers=1,
    ) -> tuple[str, str, list[str], dict[str, LanguagePreflightResult]]:
        """自动识别源语言：逐个文件做一次语言预检，定下源语言、系统提示词和 TM 语言对，并给每段文本记下候选源语言。"""
        (
            source_lang,
            system_prompt,
            detected_sources,
            tm_language_pairs,
            file_language_preflights,
            detector_call_count,
        ) = self._detect_source_languages(
            engine=engine,
            file_texts=file_texts,
            settings=settings,
            system_prompt=system_prompt,
            target_lang=target_lang,
            detect_workers=detect_workers,
            page_key="word",
            status_text="状态：正在识别每个 Word 文件的原文语言…",
        )
        self._file_source_langs = {
            path: (result.source_langs[0] if result.source_langs else AUTO_SOURCE_LANG)
            for path, result in file_language_preflights.items()
        }
        for file_item, text_set in zip(self._files, file_texts):
            result = file_language_preflights.get(str(file_item.path))
            if result is None:
                continue
            for text in text_set:
                text_source_candidates.setdefault(text, set()).update(result.source_langs)
        self._log_source_language_summary(
            detector_call_count, detected_sources, tm_language_pairs
        )
        return source_lang, system_prompt, tm_language_pairs, file_language_preflights

    def _report_residuals(
        self,
        outcome: ResidualRepairOutcome,
        *,
        quality_issues,
        review_marks,
        segment_locations,
    ) -> None:
        """R6.2 的结果写进复核清单（流程在 ``rules_task.run_residual_repair``）：逐个位置列出改好的和
        改不了的，改不了的段落标需复核。"""
        residual_result = outcome.residual
        if residual_result.fixes:
            _add_quality_issues(
                quality_issues,
                segment_locations,
                list(residual_result.fixes.keys()),
                problem="译文中含有未翻译的编号",
                status="已按全文的编号写法自动修正，无需处理。",
                severity="resolved",
            )
        if outcome.repaired_total:
            _add_quality_issues(
                quality_issues,
                segment_locations,
                outcome.accepted_sources,
                problem=RESIDUAL_PROBLEM,
                status="已自动补译，通过了自动检查。",
                severity="resolved",
            )
        still_needs_review = outcome.still_needs_review
        if still_needs_review:
            for unit in still_needs_review:
                _set_review_mark(review_marks, unit.source_text, MIXED_MARK_UNRESOLVED)
                spans_desc = "、".join(f"«{span}»" for span in unit.spans)
                reject_desc = (
                    "；自动补译没有通过："
                    + "；".join(outcome.reject_reasons[unit.source_text])
                    if unit.source_text in outcome.reject_reasons
                    else ""
                )
                _add_quality_issues(
                    quality_issues,
                    segment_locations,
                    [unit.source_text],
                    problem=RESIDUAL_PROBLEM,
                    status=f"未翻译的部分：{spans_desc}{reject_desc}，需人工复核。",
                    severity="needs_review",
                )
            # 下面两条说的是整批为什么没补完：没补上的每一段上面都已逐条标了需复核，这里只是提示。
            if outcome.over_cap_count:
                quality_issues.append(
                    {
                        "file": "",
                        "kind": "document",
                        "location": "residual.repair_cap",
                        "location_label": "整批任务",
                        "section_path": "正文",
                        "snippet": "",
                        "problem": "部分遗留原文本次未自动补译",
                        "status": (
                            f"需要补译的内容超出单次自动补译上限（{_RESIDUAL_REPAIR_MAX_UNITS} 条），"
                            f"其中 {outcome.over_cap_count} 条本次未尝试，重新运行任务可继续补译。"
                        ),
                        "severity": "info",
                    }
                )
            if outcome.breaker_tripped:
                quality_issues.append(
                    {
                        "file": "",
                        "kind": "document",
                        "location": "residual.repair_breaker",
                        "location_label": "整批任务",
                        "section_path": "正文",
                        "snippet": "",
                        "problem": "自动补译连续失败，已停止",
                        "status": (
                            "部分内容未尝试补译；请确认网络和模型连接正常后重新运行任务，以继续补译。"
                        ),
                        "severity": "info",
                    }
                )
            self._log(
                "WARN",
                f"有 {len(still_needs_review)} 条译文中仍残留未翻译的原文，已列入待复核。",
            )
        if outcome.residual.released_notes:
            # 万/亿等数量单位残留：不拦发布，但报告里留痕
            _add_quality_issues(
                quality_issues,
                segment_locations,
                [unit.source_text for unit in outcome.residual.released_notes],
                problem="译文保留了「万/亿」等数量单位",
                status="通常不影响理解，如需统一可人工调整。",
                severity="resolved",
            )

    def _normalize_heading_style(
        self,
        *,
        global_translations,
        quality_issues,
        segment_locations,
        target_lang,
    ) -> str | None:
        """全篇标题写法巡检：多数派写法可确定时直接改写词典，返回采用的多数派（没有则 None）。"""
        heading_observations = [
            (source, target, source)
            for source, target in global_translations.items()
            if is_section_heading_source(source)
        ]
        # 全篇多数派要贯通到 TM 入库口：TM 只拿到 API 未命中子集，
        # 让它自己投票可能与全篇结论相反，把库改成与交付文件相左的写法
        heading_majority: str | None = None
        if heading_observations:
            heading_consistency = check_heading_consistency(
                heading_observations, target_lang=target_lang
            )
            heading_majority = heading_consistency.majority_form
            if heading_consistency.fixes:
                global_translations.update(heading_consistency.fixes)
                self._log(
                    "OK",
                    (
                        f"已按全文最常见的写法统一 {len(heading_consistency.fixes)} 处章节标题。"
                    ),
                )
                _add_quality_issues(
                    quality_issues,
                    segment_locations,
                    list(heading_consistency.fixes.keys()),
                    problem="章节标题写法与全文多数不一致",
                    status="已按全文最常见的写法自动统一，无需处理。",
                    severity="resolved",
                )
            elif heading_consistency.outliers:
                # 多数派是序数词写法时归一需要词形知识，只报告不改写
                _add_quality_issues(
                    quality_issues,
                    segment_locations,
                    [item.unit_key for item in heading_consistency.outliers],
                    problem="章节标题写法与全文多数不一致",
                    status="统一这些写法需要改动词形，因此未自动改写；如需统一，请手动调整。",
                    severity="resolved",
                )
        return heading_majority

    def _term_sources(self, text: str, misses: list[str]) -> list[str]:
        """词条核对按请求片段记账；长段拆过片段时找回它所在的整段。"""
        if text in self._term_miss_set:
            return [text]
        return [source for source in misses if text and text in source]

    def _mark_terms_not_applied(
        self,
        term_session: TaskTermSession,
        *,
        misses: list[str],
        translations: dict[str, str],
        skip_sources: set[str],
        review_marks: dict[str, str],
        quality_issues: list[dict],
        segment_locations: dict[str, list[dict]],
        no_tm_sources: set[str],
    ) -> None:
        """未采用「始终采用」词条设定译法的段落：标记需复核、写进复核清单、不进记忆库。"""
        self._term_miss_set = set(misses)
        self._term_locations_for_text = lambda text: [
            label
            for source in self._term_sources(text, misses)
            for label in _iter_source_location_labels(source, segment_locations)
        ]
        for text in sorted(term_session.not_applied_texts()):
            for source in self._term_sources(text, misses):
                # 已经保留原文、另有复核记录的段落不再重复记一条。
                if source in skip_sources or translations.get(source) == source:
                    continue
                no_tm_sources.add(source)
                _set_review_mark(review_marks, source, MIXED_MARK_UNRESOLVED)
                _add_quality_issues(
                    quality_issues,
                    segment_locations,
                    [source],
                    problem="未采用设定译法",
                    status=term_session.not_applied_detail(text),
                    severity="needs_review",
                )
        term_session.log_not_applied()

    def _apply_typography(self, global_translations: dict[str, str], *, target_lang: str, skip: set[str]) -> None:
        """Q7 排印规则（core.typography_step）：段内格式版本跟着归一。"""
        engine = self._inline_mark_engine
        changed = typography_step.apply(
            global_translations,
            target_lang,
            skip=skip,
            marked=engine.marked_translations if engine is not None else None,
        )
        if changed:
            self._log_relayed("INFO", typography_step.log_line(len(changed)))

    def _record_key_info(
        self,
        found: Mapping[str, Sequence[KeyInfoIssue]],
        *,
        review_marks: dict[str, str],
        quality_issues: list[dict],
        segment_locations: dict[str, list[dict]],
        no_tm_sources: set[str],
    ) -> None:
        """R5.12 核对出来的段落（判断在 ``rules_task.key_info``）：标记需复核、逐位置写明原因、不进记忆库。"""
        for source, issues in found.items():
            no_tm_sources.add(source)
            _set_review_mark(review_marks, source, MIXED_MARK_UNRESOLVED)
            _add_quality_issues(
                quality_issues,
                segment_locations,
                [source],
                problem=KEY_INFO_PROBLEM,
                status=review_detail(issues),
                severity="needs_review",
            )

    def _store_final_translations_in_tm(
        self,
        *,
        api_translations,
        auto_source_lang,
        engine,
        global_translations,
        heading_majority,
        lang_pair,
        max_len,
        mixed_texts,
        model_source_results,
        quality_issues,
        recovery_review_sources,
        residual_result,
        target_lang,
        text_source_candidates,
        unresolved_review_sources,
    ) -> None:
        """把本次 API 译文的最终定稿版本（修复、标题归一之后）写进翻译记忆库。"""
        if api_translations:

            def _final_tm_text(source: str, fallback: str) -> str:
                return tm_final_text(global_translations, source, fallback)

            def _skips_tm(source: str, final_text: str) -> bool:
                return (
                    source in mixed_texts
                    or source in recovery_review_sources
                    or source in unresolved_review_sources
                    or not should_store_translation_in_tm(source, final_text)
                    or (getattr(self, "_smart_mode", False) and is_context_sensitive(source))
                    or self._context_skips_tm(source)
                )

            def _write() -> int:
                if not auto_source_lang:
                    return store_pairs(
                        [
                            (source, _final_tm_text(source, translated))
                            for source, translated in api_translations.items()
                            if not _skips_tm(source, _final_tm_text(source, translated))
                        ],
                        lang_pair=lang_pair,
                        target_lang=target_lang,
                        convention=residual_result.convention,
                        heading_majority=heading_majority,
                        max_len=max_len,
                        engine_name=engine.engine_name,
                        log=self._log,
                    )
                # 原文语言「自动」：每段按模型报回的语种定语言对，要和这段在预检里的唯一候选一致。
                candidate_entries: list[tuple[str, str, str]] = []
                for source, translated in api_translations.items():
                    final_text = _final_tm_text(source, translated)
                    candidates = text_source_candidates.get(source, set())
                    reported_codes = {
                        result.source_lang
                        for result in model_source_results.get(source, [])
                        if result.tm_eligible
                    }
                    if (
                        len(candidates) != 1
                        or len(reported_codes) != 1
                        or next(iter(reported_codes)) not in candidates
                        or _skips_tm(source, final_text)
                    ):
                        continue
                    pair = build_lang_pair(target_lang, source_lang=next(iter(reported_codes)))
                    candidate_entries.append((pair, source, final_text))
                if not candidate_entries:
                    return 0
                hygiene = sanitize_tm_pairs(
                    [(source, text) for _pair, source, text in candidate_entries],
                    target_lang=target_lang,
                    convention=residual_result.convention,
                    heading_majority=heading_majority,
                )
                for level, message in tm_hygiene_log_lines(hygiene):
                    self._log(level, message)
                normalized_targets = dict(hygiene.pairs)
                rejected_sources = {source for source, _reason in hygiene.rejected}
                pairs_to_insert: dict[str, list[tuple[str, str]]] = {}
                for pair, source, text in candidate_entries:
                    if source in rejected_sources:
                        continue
                    pairs_to_insert.setdefault(pair, []).append((source, normalized_targets.get(source, text)))
                return sum(
                    tm_manager.insert_batch(entries, pair, max_len, engine.engine_name, sync_reverse=False)
                    for pair, entries in pairs_to_insert.items()
                )

            self._retire_stale_terms()
            # 写库失败不许弄死任务（与 Excel 同一个口子 ``write_memory_safely``）：只降级为 WARN +
            # 报告条目，阶段 3 照常写文件。
            written, tm_write_message = write_memory_safely(_write)
            if tm_write_message:
                self._log("WARN", tm_write_message)
                quality_issues.append(
                    {
                        "file": "",
                        "kind": "document",
                        "location": "tm.write_failed",
                        "location_label": "整批任务",
                        "section_path": "正文",
                        "snippet": "",
                        "problem": "记忆库写入失败",
                        "status": tm_write_message
                        + " 下次翻译相同内容时将重新请求模型，可稍后重新运行以补存。",
                        "severity": "info",
                    }
                )
            if written:
                self._log("INFO", f"已存入记忆库 {written} 条")

    def _numbering_templates(self, engine, source_path, target_lang: str, source_lang: str | None, file_item) -> dict[str, str]:
        """这份文件编号格式里的字（「Article %1」）请模型翻一次；翻不出来的沿用原格式。"""
        file_name = file_item.name
        session = getattr(self, "_word_facts_session", None) or office_parse_cache.WordFactsSession(
            protect_front_matter=getattr(self, "_protect_front_matter", False),
            revision_mode=getattr(self, "_revision_mode", "skip"),
            should_stop=getattr(self, "stop_requested", None),
        )

        def _read_direct() -> list[str]:
            try:
                return list(collect_numbering_templates(unwrap_wrapper_tags(Document(str(source_path)))))
            except Exception as exc:  # noqa: BLE001 - 读不出编号格式就照原样写，不挡成品。
                logger.debug(f"Word 编号格式读取失败 {file_name}：{exc!r}")
                return []

        templates = session.numbering_templates(
            source_path,
            from_facts=word_document.word_numbering_templates_from_facts,
            fallback=_read_direct,
        )
        if not templates:
            return {}
        translated = review_replay.recall(
            "numbering",
            # 带上文件：几份文件的编号格式常常一样，每份各问一次，回答可能不同。
            [str(file_item.path), templates, target_lang, source_lang or "auto"],
            lambda: translate_numbering_templates(engine, templates, target_lang, source_lang or "auto"),
        )
        plan = review_replay.current()
        if plan is not None and plan.legacy and plan.asked_before("numbering", templates, target_lang, source_lang):
            # 以前的任务只记着第一份文件问到的回答：后面的文件要和现在的成品对得上才写回。
            plan.unsure(file_item.path, partial(numbering_matches, [translated.get(item, item) for item in templates]))
        missing = [item for item in templates if item not in translated]
        if missing:
            self._log(
                "WARN",
                f"{file_name}：{len(missing)} 种编号格式没能翻译，成品里沿用原文（如「{missing[0]}」）。",
            )
        return translated

    def _write_file_output(
        self,
        *,
        _note_stop_without_discarding,
        already_target_sources,
        coverage_plans,
        engine,
        file_item,
        file_results,
        file_texts,
        front_matter_summaries,
        global_translations,
        hits,
        index,
        misses,
        mixed_texts,
        output_dir,
        phase_total,
        preprocess_summaries,
        process_paths,
        process_work_dir,
        quality_issues,
        reserved_output_paths,
        review_marks,
        settings,
        source_lang,
        source_root,
        still_needs_review,
        target_lang,
        word_output,
        unresolved_review_sources: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        """阶段 3 的一个文件：把已算好的译文写进它的 Word 副本，记下结果与质量问题。"""
        _note_stop_without_discarding(
            "任务已停止，停止前已获得的译文将照常写入文档并存入记忆库，未完成部分保留原文。"
        )
        already_failed = any(
            result.get("source_path") == str(file_item.path)
            and not result.get("success")
            for result in file_results
        )
        if already_failed:
            return

        self._file_progress.emit(file_item.path, "active", "generate")

        self._queue.put(
            ProgressMsg(
                phase_index=3,
                phase_total=phase_total,
                phase_name="生成文件",
                step_done=index,
                step_total=len(self._files),
            )
        )
        self._log("INFO", f"生成文件：{file_item.name}（{index + 1}/{len(self._files)}）")
        rel_subdir = self._source_layout().subdir(file_item.path)

        stage_handle = None
        file_issues_at_start = len(quality_issues)
        reserved_before = set(reserved_output_paths)
        committed_out_path = None
        success_record = None
        # 自动识别时按这个文件自己认出的语言写出、体检；没做预检（选了具体语言）就是任务的语言。
        file_source_lang = self._file_source_langs.get(str(file_item.path), source_lang)
        try:
            t0 = datetime.now()
            source_path = process_paths[index] if index < len(process_paths) else file_item.path
            output_source_name = _word_output_source_name(file_item.path)
            if word_output.translate_output_filename:
                original_stem = Path(output_source_name).stem

                def translate_stem() -> str | None:
                    try:
                        return translate_output_stem(engine, original_stem, target_lang, file_source_lang)
                    except Exception as exc:
                        logger.debug(f"Word 输出文件名翻译失败原始错误：{exc!r}")
                        return None  # 没翻成也记下来，写回时不会拿到同名文件的译名

                translated_stem = review_replay.recall(
                    "output_stem", [str(file_item.path), original_stem, target_lang, file_source_lang], translate_stem
                )
                if translated_stem is None:
                    translated_stem = original_stem
                    self._log(
                        "WARN",
                        f"文件名翻译未完成，沿用原文件名：{Path(output_source_name).name}",
                    )
                if translated_stem == original_stem:
                    self._log(
                        "INFO",
                        f"文件名沿用原名：{Path(output_source_name).name}",
                    )
                if translated_stem != original_stem:
                    output_source_name = f"{translated_stem}{Path(output_source_name).suffix}"
            output_source_name = avoid_bilingual_name_collision(
                output_dir / rel_subdir,
                output_source_name,
                target_lang,
                reserved_output_paths,
                translation_only=settings.word_output.output_translation_only,
            )
            final_output_dir = output_dir / rel_subdir
            final_output_dir.mkdir(parents=True, exist_ok=True)
            stage_handle = tempfile.TemporaryDirectory(
                prefix=".word-task-staging-", dir=process_work_dir
            )
            staged_output_dir = Path(stage_handle.name)
            write_log_messages: list[str] = []
            mark_counts: list[int] = []
            # 写回时按这份文件实际有几处修订统计：扫描期那份计数用的是扫描时的副本，
            # 这份是真正要写出去的那一份，数对不上就按实际的报。
            revision_stats_box: list[RevisionWriteStats] = []
            numbering_stats: NumberingWriteStats | None = None
            if self._untranslated_only:
                coverage_plan = coverage_plans[index] if index < len(coverage_plans) else None
                if coverage_plan is None:
                    raise ValueError("补译前的内容核对未完成，为避免写入错误位置，未输出此文件。")
                out_path = write_untranslated_docx(
                    source_path=source_path,
                    output_dir=staged_output_dir,
                    plan=coverage_plan,
                    translations=global_translations,
                    target_lang=target_lang,
                    source_lang=file_source_lang,
                    output_name=output_source_name,
                    review_marks=(
                        review_marks
                        if settings.word_review.highlight_unresolved
                        else None
                    ),
                    review_mark_colors=settings.word_review.mark_colors,
                    existing_highlight_policy=settings.word_review.existing_highlight_policy,
                    log_callback=write_log_messages.append,
                    translate_headers_footers=self._translate_headers_footers,
                    output_translation_only=settings.word_output.output_translation_only,
                    issue_callback=lambda info: quality_issues.append(
                        _word_write_issue(
                            file_name=_file_result_identity(
                                file_item, source_root
                            ),
                            info=info,
                        )
                    ),
                    revision_mode=self._revision_mode,
                    revision_callback=revision_stats_box.append,
                    failed_sources=set(review_marks),
                    marked_translations=(
                        self._inline_mark_engine.marked_translations if self._inline_mark_engine else None
                    ),
                    formula_flags=self._formula_flags or None,
                    numbering_templates=(
                        self._numbering_templates(engine, source_path, target_lang, file_source_lang, file_item)
                        if settings.word_output.output_translation_only
                        else None
                    ),
                )
            else:
                numbering_box: list[NumberingWriteStats] = []
                out_path = write_bilingual_docx(
                    source_path=source_path,
                    output_dir=staged_output_dir,
                    translations=global_translations,
                    target_lang=target_lang,
                    source_lang=file_source_lang,
                    output_name=output_source_name,
                    review_marks=(
                        review_marks
                        if settings.word_review.highlight_unresolved
                        else None
                    ),
                    review_mark_colors=settings.word_review.mark_colors,
                    existing_highlight_policy=settings.word_review.existing_highlight_policy,
                    log_callback=write_log_messages.append,
                    issue_callback=lambda info: quality_issues.append(
                        _word_write_issue(
                            file_name=_file_result_identity(
                                file_item, source_root
                            ),
                            info=info,
                        )
                    ),
                    protect_front_matter=self._protect_front_matter,
                    translate_headers_footers=self._translate_headers_footers,
                    output_translation_only=settings.word_output.output_translation_only,
                    marked_translations=(
                        self._inline_mark_engine.marked_translations if self._inline_mark_engine else None
                    ),
                    formula_flags=self._formula_flags or None,
                    layout_only_cells=self._layout_only_cells or None,
                    revision_mode=self._revision_mode,
                    revision_callback=revision_stats_box.append,
                    failed_sources=set(review_marks),
                    keep_numbering=True,
                    numbering_templates=self._numbering_templates(
                        engine, source_path, target_lang, file_source_lang, file_item
                    ),
                    numbering_callback=numbering_box.append,
                )
                numbering_stats = numbering_box[0] if numbering_box else None
            revision_stats = revision_stats_box[0] if revision_stats_box else None
            residual_count = _append_post_write_coverage_issues(
                issues=quality_issues,
                file_name=_file_result_identity(file_item, source_root),
                output_path=out_path,
                target_lang=target_lang,
                source_lang=file_source_lang,
                protect_front_matter=self._protect_front_matter,
                review_mark_colors=settings.word_review.mark_colors,
                existing_highlight_policy=(
                    settings.word_review.existing_highlight_policy
                    if settings.word_review.highlight_unresolved
                    else None
                ),
                mark_log_callback=mark_counts.append,
                # 写盘前残留巡检已逐位置报过的段落（带修复拒收理由），
                # 成品体检不再重复报，防止同一处残留数成两条待办
                pre_reported_residual_sources={
                    unit.source_text.strip() for unit in still_needs_review
                },
                pre_reported_translations={
                    unit.source_text: global_translations.get(unit.source_text, "") for unit in still_needs_review
                },
                already_target_sources=already_target_sources,
                # 重译、复查后仍未通过的段落已经逐位置报过「需复核」（带原因），成品体检不再
                # 给同一段另报一条「输出文档仍存在未译源文」
                pre_reported_source_texts=unresolved_review_sources,
                # 用户停止后还是原文的段落是「停止时尚未翻译」，由续译补，不算需复核。
                # 持续限流自行收尾时那些段落是真没翻成，照常标记复核。
                report_untranslated=not self._user_stop_requested,
            )
            final_path = final_output_dir / out_path.name
            elapsed = (datetime.now() - t0).total_seconds()
            this_file_texts = file_texts[index]
            this_tm = sum(1 for text in this_file_texts if text in hits)
            this_api = sum(1 for text in this_file_texts if text in misses or text in mixed_texts)
            success_record = {
                "name": file_item.name,
                "source_path": str(file_item.path),
                "output": str(final_path),
                "success": True,
                # 这份文件读到的待译文字条数；0 条时界面写「没有需要翻译的文字」，不只写「已生成」。
                # 补译时这里只剩没译的部分，0 条不代表本来没字，不带。
                **({} if self._untranslated_only else {"source_text_count": len(this_file_texts)}),
                "preprocess": (
                    preprocess_summaries[index]
                    if index < len(preprocess_summaries)
                    else {}
                ),
                "front_matter": (
                    front_matter_summaries[index]
                    if index < len(front_matter_summaries)
                    else {}
                ),
                # 这份文件对未接受的修订是怎么处理的：任务记录里要写「跳过了 N 处修订
                # （保持原文）」/「翻译了 N 处修订（保留修订标记）」，事后好查。
                "revisions": (
                    revision_stats.as_dict()
                    if revision_stats is not None
                    else {}
                ),
                # 保留自动编号的结果；双语出现第 5 级及以下时带 notice，界面在这份文件下面提醒。
                "numbering": _numbering_record(
                    numbering_stats,
                    translation_only=settings.word_output.output_translation_only,
                ),
                "issues": [
                    issue
                    for issue in quality_issues
                    if issue.get("file")
                    == _file_result_identity(file_item, source_root)
                ],
            }
            wrote(final_path, out_path)
            _publish_word_file(out_path, final_path)
            committed_out_path = final_path
            self._position_outputs[_file_result_identity(file_item, source_root)] = Path(final_path)
            metadata = build_translation_metadata(
                surface="word",
                source_path=file_item.path,
                target_lang=target_lang,
                source_lang=source_lang,
                parameters=metadata_parameters(settings, "word"),
                output_mode=word_output.output_mode,
                fallback_used=getattr(getattr(self, "_output_resolution", None), "fallback_used", ""),
                continued_from=self._continued_from.get(str(file_item.path)),
            )
            if not write_translation_metadata(final_path, metadata):
                logger.debug("Word 输出文件不支持写入 XL_Translator 文件属性：%s", final_path)
            record_output(
                getattr(self, "_process_work_dir", None), "word", final_path,
                self._side_digests.get(str(file_item.path), ""),
                baseline=source_path if str(file_item.path) in self._continued_from else None,
            )
            file_results.append(success_record)
            self._file_progress.emit(
                file_item.path, "generated", "generate",
                result={
                    key: value
                    for key, value in success_record.items()
                    if key != "source_path"
                },
            )
            try:
                for message in write_log_messages:
                    self._log(*split_log_prefix(message))
                numbering_notice = success_record["numbering"].get("notice")
                if numbering_notice:
                    self._log("WARN", f"{file_item.name}：{numbering_notice}")
                for count in mark_counts:
                    self._log(
                        "INFO",
                        f"{file_item.name}：已在输出文档标记 {count} 处需复核位置。",
                    )
                if residual_count and not self._user_stop_requested:
                    self._log(
                        "WARN",
                        (
                            f"{file_item.name}：输出文档中仍有 {residual_count} 处疑似未翻译的原文，已写入质量报告。"
                        ),
                    )
                self._task_logger.file_done(
                    filename=file_item.name,
                    elapsed=elapsed,
                    tm_hits=this_tm,
                    api_calls=this_api,
                )
                self._log("OK", f"文件完成：{file_item.name}")
            except Exception as exc:  # noqa: BLE001 - 文件已提交，统计故障只告警
                logger.warning(f"Word 文件已写出，但完成日志或统计失败：{exc!r}")
        except Exception as exc:
            if committed_out_path is not None:
                logger.warning(f"Word 文件已写出，但结果登记失败：{exc!r}")
                if success_record is not None and success_record not in file_results:
                    file_results.append(success_record)
                return
            del quality_issues[file_issues_at_start:]
            reserved_output_paths.difference_update(
                reserved_output_paths - reserved_before
            )
            logger.debug(f"Word 文件写入失败 {file_item.name} 原始错误：{exc!r}")
            write_reason = user_facing_reason(
                exc,
                fallback="译文文件未能写出，请检查输出目录的剩余空间和写入权限。",
            )
            self._log("ERROR", f"Word 文件写入失败 {file_item.name}：{write_reason}")
            self._task_logger.file_error(file_item.name, write_reason)
            file_results.append(
                {
                    "name": file_item.name,
                    "source_path": str(file_item.path),
                    "success": False,
                    "error": write_reason,
                }
            )
            self._file_progress.emit(
                file_item.path, "failed", "generate",
                result={"error": write_reason},
            )
        finally:
            if stage_handle is not None:
                try:
                    stage_handle.cleanup()
                except Exception as exc:  # noqa: BLE001 - 不掩盖已提交文件的状态
                    logger.warning(f"Word 临时目录清理失败：{exc!r}")

    def _record_unfinished_after_stop(
        self,
        file_results: list[dict],
        *,
        target_lang: str,
        source_lang: str,
    ) -> int | None:
        """停止后逐个写出的文件数「还是原文的段落」，记到逐文件结果上并返回合计。

        文件状态据此从绿色「已生成」改成「部分翻译」；任何一个文件数不出来就返回
        None，调用方退回旧的按文本条数的说法，不报一个凑出来的数。
        """
        from core.resume_detection import count_untranslated_in_output

        if not any(entry.get("success") for entry in file_results):
            return None
        total = 0
        for entry in file_results:
            if not entry.get("success"):
                continue
            output = str(entry.get("output") or "")
            source = str(entry.get("source_path") or "")
            if not output or not source:
                return None
            count = count_untranslated_in_output(
                "word",
                output,
                source_path=source,
                target_lang=target_lang,
                source_lang=source_lang,
            )
            if count is None:
                return None
            entry["unfinished_text_count"] = count
            total += count
            self._file_progress.emit(
                source,
                "generated",
                "generate",
                result={key: value for key, value in entry.items() if key != "source_path"},
            )
        return total

    def _build_result_contract(
        self,
        *,
        file_results: list[dict],
        output_dir: str,
        elapsed_sec: float,
        tm_hit_count: int,
        api_text_count: int,
        source_lang: str,
        target_lang: str,
        preflights: dict,
        file_texts: list[set[str]],
        quality_issues: list[dict],
        recovery_outcome: _WordRecoveryOutcome,
        word_batch_stats: WordBatchRunStats,
        model_source_results: dict[str, list[TranslationLanguageResult]],
        stopped: bool,
        error_message: str = "",
        report_warning: str = "",
    ) -> dict[str, object]:
        """Build the W5D terminal result without exposing prompts or raw replies."""
        raw_by_source = {
            str(item.get("source_path") or ""): dict(item)
            for item in file_results
            if isinstance(item, dict)
        }
        files: list[dict[str, object]] = []
        for index, item in enumerate(self._files):
            raw = raw_by_source.get(str(item.path), {})
            success = bool(raw.get("success"))
            preprocess = dict(raw.get("preprocess") or {})
            front_matter = dict(raw.get("front_matter") or {})
            if raw:
                status = "succeeded" if success else "failed"
                readable_error = str(raw.get("error") or "")
            elif stopped:
                status = "unstarted"
                readable_error = "任务在开始该文件前已停止。"
            elif error_message:
                # 与 Excel 同一口径：整批失败时这份文件是「没生成」，不是「还没轮到」。
                # 以前这里记成 unstarted，同一个 Key 错误，Word 清单写「未开始」、
                # Excel 写「未生成」。
                status = "failed"
                readable_error = "任务整体失败，未输出此文件。"
            else:
                status = "unstarted"
                readable_error = "该文件未开始处理。"

            original_format = str(
                getattr(item, "format", "") or item.path.suffix.lstrip(".")
            ).lower()
            conversion_required = original_format == "doc"
            files.append(
                {
                    "name": item.name,
                    "source_path": str(item.path),
                    "source_relative_path": _file_result_identity(item, self._source_root),
                    "format": original_format,
                    "status": status,
                    "success": success,
                    **(
                        {"source_text_count": raw["source_text_count"]}
                        if raw.get("source_text_count") is not None
                        else {}
                    ),
                    "output": str(raw.get("output") or ""),
                    "conversion": {
                        "required": conversion_required,
                        "path": "temporary_docx" if conversion_required else "not_required",
                        "method": str(
                            preprocess.get("conversion_method")
                            or ("not_started" if conversion_required else "not_required")
                        ),
                        "fidelity": str(
                            preprocess.get("conversion_fidelity")
                            or ("not_started" if conversion_required else "not_required")
                        ),
                        "fallback_messages": list(
                            preprocess.get("conversion_fallback_messages") or []
                        ),
                    },
                    "numbering": {
                        "method": str(preprocess.get("numbering_method") or "not_started"),
                        "fallback_messages": list(
                            preprocess.get("numbering_fallback_messages") or []
                        ),
                        "labels_seen": int(preprocess.get("labels_seen") or 0),
                        "labels_materialized": int(
                            preprocess.get("labels_prepended") or 0
                        ),
                    },
                    "front_matter": {
                        "requested": bool(front_matter.get("requested")),
                        "found": bool(front_matter.get("found")),
                        "protected_paragraph_count": int(
                            front_matter.get("protected_paragraph_count") or 0
                        ),
                        "heading_text": str(front_matter.get("heading_text") or ""),
                    },
                    "review_items": list(raw.get("issues") or []),
                    "error": readable_error,
                    # 停止后才有：产物里还是原文的段落数（与续译检测同一口径），
                    # 界面据此把这一行标成「部分翻译」。没有就不带这个键。
                    **(
                        {"unfinished_text_count": int(raw["unfinished_text_count"])}
                        if raw.get("unfinished_text_count") is not None
                        else {}
                    ),
                }
            )

        # One document position can collect several judgments: the batch runner records
        # "重试后仍未获得有效译文", then the post-write coverage pass records "输出文档仍
        # 存在未译源文" for the same paragraph. Counting judgments told the user to look
        # for five places when the document holds three, so the count is per position
        # (CONTEXT.md 位置计数) — every judgment sentence is kept, joined into the row.
        review_items: list[dict[str, object]] = []
        review_counts: dict[str, int] = {}
        merged_by_position: dict[tuple[str, ...], dict[str, object]] = {}
        for issue in quality_issues:
            if not isinstance(issue, dict):
                continue
            severity = str(issue.get("severity") or "needs_review")
            item = {
                "file": str(issue.get("file") or ""),
                **({"position": issue["position"]} if issue.get("position") else {}),
                "section_path": str(issue.get("section_path") or "正文"),
                "location": str(issue.get("location_label") or "未知位置"),
                "snippet": str(issue.get("snippet") or ""),
                "problem": str(issue.get("problem") or ""),
                "action": str(issue.get("status") or ""),
                "severity": severity,
            }
            key = (
                str(item["file"]),
                str(item["section_path"]),
                str(item["location"]),
                str(item["snippet"]),
                severity,
            )
            existing = merged_by_position.get(key)
            if existing is None:
                merged_by_position[key] = item
                review_items.append(item)
                review_counts[severity] = review_counts.get(severity, 0) + 1
                continue
            existing["problem"] = _merge_sentences(
                str(existing.get("problem") or ""), str(item["problem"])
            )
            existing["action"] = _merge_sentences(
                str(existing.get("action") or ""), str(item["action"])
            )

        language_files: list[dict[str, object]] = []
        for index, item in enumerate(self._files):
            preflight = preflights.get(str(item.path))
            if preflight is not None:
                preflight_payload = preflight.to_dict(target_lang)
            else:
                preflight_payload = {
                    "source_langs": [source_lang] if self._source_lang != "auto" else [],
                    "requested": False,
                    "request_count": 0,
                }
            actual_counts: dict[str, int] = {}
            for text in file_texts[index] if index < len(file_texts) else ():
                codes = {
                    result.source_lang
                    for result in model_source_results.get(text, [])
                    if result.tm_eligible
                }
                if len(codes) == 1:
                    code = next(iter(codes))
                    actual_counts[code] = actual_counts.get(code, 0) + 1
            language_files.append(
                {
                    "source_path": _file_result_identity(item, self._source_root),
                    "preflight": preflight_payload,
                    "candidate_text_count": len(file_texts[index]) if index < len(file_texts) else 0,
                    "actual_source_counts": actual_counts,
                    "model_source_reports": (
                        "per_item" if self._source_lang == "auto" else "manual_authority"
                    ),
                }
            )

        succeeded = sum(1 for item in files if item["status"] == "succeeded")
        failed = sum(1 for item in files if item["status"] == "failed")
        unstarted = sum(1 for item in files if item["status"] == "unstarted")
        recovered_count = _sources_position_count(
            recovery_outcome.fixed_sources,
            None,
        )
        unresolved_count = _sources_position_count(
            recovery_outcome.unresolved_sources,
            None,
        )
        semantic_accepted_count = _sources_position_count(
            recovery_outcome.semantic_review_results,
            None,
        )
        semantic_checked_count = max(
            semantic_accepted_count,
            int(recovery_outcome.semantic_check_count or 0),
        )
        return {
            "files": files,
            "kpi": {
                "selected_file_count": len(self._files),
                "succeeded_file_count": succeeded,
                "failed_file_count": failed,
                "unstarted_file_count": unstarted,
                "output_dir": output_dir,
                "elapsed_sec": elapsed_sec,
                "tm_hit_count": tm_hit_count,
                "model_translation_text_count": api_text_count,
                "review_text_count": len(review_items),
                "auto_recovered_text_count": recovered_count,
            },
            "recovery": {
                "strict_retry_attempts": self._word_batch.strict_retry_attempts,
                "recovered_count": recovered_count,
                "unresolved_count": unresolved_count,
                "semantic_checked_count": semantic_checked_count,
                "semantic_accepted_count": semantic_accepted_count,
                "semantic_unaccepted_count": max(
                    0, semantic_checked_count - semantic_accepted_count
                ),
                "request_batch_count": word_batch_stats.batch_count,
                "request_unit_count": word_batch_stats.unit_count,
                "split_source_count": word_batch_stats.split_source_count,
                "batch_retry_count": word_batch_stats.retry_count,
            },
            "review": {
                "counts": review_counts,
                "total_count": len(review_items),
                "items": review_items,
            },
            # 全文审校改了哪些译文（工作包 4）：单独一节，不算需复核。
            **({"full_review": self._full_review_report} if getattr(self, "_full_review_report", None) else {}),
            "language": {
                "mode": "automatic" if self._source_lang == "auto" else "manual",
                "selected_source_lang": self._source_lang,
                "target_lang": target_lang,
                "files": language_files,
            },
            "error": {"message": error_message} if error_message else {},
            "report_warning": report_warning,
            "terms": self._finish_terms(),
        }


def _prepare_word_source_for_translation(
    source_path: Path,
    *,
    use_native_preprocessing: bool,
    allow_doc_fallback: bool = False,
    # 默认按产品默认值（界面里「保护封面和目录」每次打开都是开着的，见
    # api/surfaces/word.py 的 saved_request_defaults）。关掉这个选项的调用方必须显式传
    # False——否则受保护的封面会被编号扁平化改写，跟没保护一样。
    protect_front_matter: bool = True,
    should_stop: Callable[[], bool] | None = None,
) -> _PreparedWordSource:
    """预处理一份 Word 源文件，中途失败时把本次已生成的临时 docx 一并删掉。

    临时文件是在 _build_prepared_word_source 里边生成边登记的，只有正常返回时
    调用方（converted_temp_paths）才拿得到这份清单、在任务结束的 finally 里删除。
    一旦中途抛出——最常见的是一条：.doc 已经转成 docx，接着编号预处理或归一化
    失败——那一两份和原文档同量级的 docx 就再没有谁登记过，会一直留在系统临时
    目录里。
    """
    temp_paths: list[Path] = []
    try:
        return _build_prepared_word_source(
            source_path,
            use_native_preprocessing=use_native_preprocessing,
            allow_doc_fallback=allow_doc_fallback,
            temp_paths=temp_paths,
            protect_front_matter=protect_front_matter,
            should_stop=should_stop,
        )
    except BaseException:
        # 停止信号、Ctrl-C 也是中途抛出，同样得先回收再往外抛。
        for temp_path in temp_paths:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"清理预处理临时 Word 文件失败 {temp_path}：{exc}")
        raise


def _build_prepared_word_source(
    source_path: Path,
    *,
    use_native_preprocessing: bool,
    allow_doc_fallback: bool,
    temp_paths: list[Path],
    protect_front_matter: bool,
    should_stop: Callable[[], bool] | None = None,
) -> _PreparedWordSource:
    fallback_messages: list[str] = []
    process_path = source_path
    conversion_method = "not_required"
    conversion_fidelity = "not_required"
    numbering_fallback_messages: list[str] = []

    if is_legacy_word_doc(source_path):
        conversion = convert_doc_to_docx(
            source_path,
            # Numbering pre-processing is independently configurable.  A
            # legacy .doc must still try Microsoft Word first for fidelity.
            prefer_native_word=True,
            allow_compatibility_fallback=allow_doc_fallback,
        )
        process_path = conversion.path
        conversion_method = conversion.method
        conversion_fidelity = conversion.fidelity
        temp_paths.append(conversion.path)
        fallback_messages.extend(conversion.fallback_messages)

    input_docx = process_path

    def _build_prepared() -> tuple[Path, dict[str, object]]:
        has_num = docx_has_possible_automatic_numbering(input_docx)
        # 成品保留 Word 自动编号（core/word_numbering.py，maple 2026-12-01）：不再在翻译前用
        # 本机 Word / LibreOffice 把编号转成文字，``use_native_preprocessing`` 只剩兼容旧设置。
        # 只有和受保护的封面/目录共用一个列表的编号，照旧由程序转成文字。
        # 「保护封面和目录」也必须管到这一步：预处理产物就是抽取和写回读的那份源文件，
        # 这里对全文扁平化等于在翻译之前就把封面/目录的自动编号改写成正文文字。
        norm = normalize_docx_automatic_numbering(
            input_docx,
            protect_front_matter=protect_front_matter,
            keep_numbering=True,
        )
        temp_paths.append(norm.path)
        try:
            # 从 PDF 复制过来的段落里，句中折行的手动换行先换成空格，模型才拿得到整句
            joined = join_wrapped_line_breaks_in_file(norm.path)
        except BaseException:
            try:
                norm.path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"清理预处理临时 Word 文件失败 {norm.path}：{exc}")
            raise
        return norm.path, {
            "schema": 1,
            "has_automatic_numbering": bool(has_num),
            "labels_seen": int(norm.stats.labels_seen),
            "labels_prepended": int(norm.stats.labels_prepended),
            "numbering_kept": int(norm.stats.numbering_kept),
            "joined_breaks": int(joined),
        }

    prepared_path, meta, from_cache = office_parse_cache.get_or_build_word_prepared(
        input_docx,
        protect_front_matter=protect_front_matter,
        dest_factory=lambda: word_document.temp_docx_path(source_path),
        builder=_build_prepared,
        should_stop=should_stop,
    )
    process_path = prepared_path
    temp_paths.append(prepared_path)
    has_automatic_numbering = bool(meta.get("has_automatic_numbering", False))
    labels_seen = int(meta.get("labels_seen", 0) or 0)
    labels_prepended = int(meta.get("labels_prepended", 0) or 0)
    numbering_kept = int(meta.get("numbering_kept", 0) or 0)
    joined_breaks = int(meta.get("joined_breaks", 0) or 0)
    if from_cache:
        logger.debug(f"Word 预处理命中共用解析缓存：{source_path.name}")
    if joined_breaks:
        logger.info(f"Word 预处理：{joined_breaks} 处句中手动换行已并回句子 {source_path.name}")

    method_parts: list[str] = []
    if conversion_method != "not_required":
        method_parts.append(f".doc 转换：{conversion_method}")
    if not has_automatic_numbering:
        method_parts.append("自动编号：未检测到")
    else:
        method_parts.append("自动编号：保留为 Word 自动编号")
        if labels_seen:
            method_parts.append("和封面目录共用的编号已转成文字")

    return _PreparedWordSource(
        path=process_path,
        method="；".join(method_parts),
        temp_paths=tuple(dict.fromkeys(temp_paths)),
        fallback_messages=tuple(fallback_messages),
        labels_seen=labels_seen,
        labels_prepended=labels_prepended,
        conversion_method=conversion_method,
        conversion_fidelity=conversion_fidelity,
        numbering_method="kept" if has_automatic_numbering else "not_needed",
        numbering_kept=numbering_kept,
        numbering_fallback_messages=tuple(numbering_fallback_messages),
    )


def _numbering_record(stats: NumberingWriteStats | None, *, translation_only: bool) -> dict:
    if stats is None:
        return {}
    record = stats.as_dict()
    if not translation_only and stats.deep_text_paragraphs:
        record["notice"] = DEEP_LEVEL_NOTICE
    return record


def _word_output_source_name(path: Path) -> str:
    return f"{path.stem}.docx" if is_legacy_word_doc(path) else path.name


def _file_result_identity(file_item: WordFileItem, source_root: Path | None) -> str:
    if source_root is not None:
        try:
            return str(file_item.path.relative_to(source_root))
        except ValueError:
            pass
    return str(file_item.path)


def _cleanup_converted_word_paths(
    paths: list[Path],
    log_callback: Callable[[str, str], None],
) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except Exception as exc:
            log_callback(
                "WARN",
                f"临时 Word 转换文件清理失败 {path.name}: "
                + user_facing_reason(exc, fallback="无法删除临时文件。"),
            )


def _needs_word_translation_retry(
    source: str,
    translated: str | None,
    *,
    source_lang: str,
    target_lang: str = "",
) -> bool:
    """Whether a Word source paragraph should be retried before writing."""
    return not _evaluate_word_translation(
        source,
        translated,
        source_lang=source_lang,
        target_lang=target_lang,
        allow_recovery=False,
    ).accepted


@with_purpose("heading_review")
def _run_header_footer_batch(
    engine,
    lines: list[str],
    *,
    source_lang: str,
    target_lang: str,
    api_scheduler: WeightedApiScheduler | None,
    error_callback: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[tuple[str, str]]:
    """一次请求补一批页眉页脚行，返回等长的 (整行成品, 新增译文)。

    出错返回空列表——上层按「这一批没拿到结果」处理，那些行原样保留。这里不往上抛
    任何异常（包括 key 不可用）：这一趟跑在阶段 2 的最后，正文译文已经全部拿到手，
    为了几行页眉把整批任务掀掉不划算，写一条 WARNING 让用户知道即可。
    """
    if not lines or (should_stop is not None and should_stop()):
        return []
    system_prompt = build_header_footer_prompt(
        source_lang=source_lang,
        target_lang=target_lang,
    )
    user_payload = build_header_footer_payload(lines)
    weight = estimate_api_request_weight(lines, system_prompt)
    request_generation: int | None = None
    try:
        if api_scheduler is None:
            raw = engine.chat(system_prompt, user_payload)
        else:
            with api_scheduler.slot(
                weight,
                category=API_REQUEST_CATEGORY_RECOVERY,
                should_stop=should_stop,
            ) as lease:
                request_generation = lease.generation
                raw = engine.chat(system_prompt, user_payload)
    except Exception as exc:  # noqa: BLE001 - 补不上就原样留着，不连累已经翻好的正文
        if isinstance(exc, ApiSchedulerAcquireCancelled) or (should_stop is not None and should_stop()):
            return []
        if api_scheduler is not None and not is_local_engine_name(engine.engine_name):
            decision = handle_api_concurrency_limit(
                exc,
                scheduler=api_scheduler,
                request_generation=request_generation,
                context_label="Word 页眉页脚",
                error_callback=error_callback,
                should_stop=should_stop,
            )
            if decision is not None:
                return _run_header_footer_batch(
                    engine,
                    lines,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    api_scheduler=api_scheduler,
                    error_callback=error_callback,
                    should_stop=should_stop,
                )
        if error_callback is not None:
            logger.debug(f"页眉页脚批次失败原始错误：{exc!r}")
            error_callback(
                f"  → 页眉页脚：一批共 {len(lines)} 行未获得译文，已原样保留："
                + user_facing_reason(exc, fallback="模型服务返回了错误。")
            )
        return []
    slots = parse_header_footer_response(raw, len(lines))
    if is_traditional_chinese(target_lang):
        slots = [(to_traditional(line), to_traditional(added)) for line, added in slots]
    return slots


def _nonblank_lines(text: str) -> list[str]:
    return [line for line in str(text or "").split("\n") if line.strip()]


def _cell_lines_match(source: str, translation: str) -> bool:
    """译文能不能按行写回这一格：行数与原文一致（多出来的空行不算）。"""
    return cell_line_groups(str(translation or "").split("\n"), _nonblank_lines(source)) is not None


def _cell_line_mismatches(
    global_translations: dict[str, str],
    segment_locations: dict[str, list[dict]],
) -> list[str]:
    """表格单元格里，译文行数和原文对不上、写回时会退成「原文 + 译文」的那些原文。

    夹杂多种语言的格子（替换式译文）走的是逐段拼接，不在这里重译。
    """
    pending: list[str] = []
    for source, value in global_translations.items():
        if "\n" not in source or not value or is_replace_translation(value):
            continue
        if not any(item.get("kind") == "table_cell" for item in segment_locations.get(source) or ()):
            continue
        translation = str(value).strip()
        if not translation or translation == source.strip():
            continue
        if not _cell_lines_match(source, translation):
            pending.append(source)
    return pending


# 页眉页脚里只差数字的几行（「Page 1」「Page 2」「Page 3」）：每页各自翻，模型每次写法
# 略有不同（本机实测「第 1 页」「第2页」「第3页」）。取第一页的译文当样板，其余页换上
# 各自的数字。
_DIGIT_RUN_RE = re.compile(r"\d+")


def _numbered_line_key(source: str) -> str | None:
    if not _DIGIT_RUN_RE.search(source):
        return None
    return " ".join(_DIGIT_RUN_RE.sub("#", source).split())


def _fill_numbered_line(source: str, translation: str, other: str) -> str | None:
    """按 ``source`` → ``translation`` 的写法，给只差数字的 ``other`` 写出译文。

    样板里每个数字都要在译文里原样出现一次、译文里也不能多出别的数字（模型写成
    「第一页」这类就对不上），否则返回 None，让这一行保留它自己的译文。
    """
    source_numbers = [int(run) for run in _DIGIT_RUN_RE.findall(source)]
    other_runs = _DIGIT_RUN_RE.findall(other)
    if len(other_runs) != len(source_numbers) or len(set(source_numbers)) != len(source_numbers):
        return None
    translation_numbers = [int(run) for run in _DIGIT_RUN_RE.findall(translation)]
    if sorted(translation_numbers) != sorted(source_numbers):
        return None
    return _DIGIT_RUN_RE.sub(lambda match: other_runs[source_numbers.index(int(match.group()))], translation)


def _numbered_header_footer_fills(
    global_translations: dict[str, str],
    segment_locations: dict[str, list[dict]],
) -> dict[str, str]:
    """页眉页脚里只差数字的各行，按其中数字最小那行的译文统一写法；返回要改的那些。"""
    groups: dict[str, list[str]] = {}
    for source, value in global_translations.items():
        if not value or is_replace_translation(value):
            continue
        if not any(item.get("kind") in _HEADER_FOOTER_KINDS for item in segment_locations.get(source) or ()):
            continue
        key = _numbered_line_key(source)
        if key is not None:
            groups.setdefault(key, []).append(source)
    fills: dict[str, str] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        candidates = [
            source for source in members
            if len(set(numbers := _DIGIT_RUN_RE.findall(source))) == len(numbers)
        ]
        if not candidates:
            continue
        leader = min(candidates, key=lambda source: [int(run) for run in _DIGIT_RUN_RE.findall(source)])
        template = str(global_translations[leader]).strip()
        for source in members:
            if source == leader:
                continue
            filled = _fill_numbered_line(leader, template, source)
            if filled is not None and filled != global_translations[source]:
                fills[source] = filled
    return fills


# 「标题类文字」：大标题、各节小标题、页眉页脚。它们分在不同批里翻，同一个词前后
# 可能译成两种说法（本机实测：大标题和页脚「Méthodologie d’intervention」译「施工方法」，
# 第 2 节小标题「Planning prévisionnel des interventions」那批却译成「干预预安排」）。
_TITLE_MAX_CHARS = 80
_TITLE_MAX_WORDS = 10
_TITLE_MAX_CJK = 30
_TITLE_SENTENCE_END = tuple(".;:!?。；：！？,，")
_TITLE_BULLETS = tuple("•▪●◦■○‣⁃-–—*")
_TITLE_WORD_MAX_TEXTS = 8  # 出现在更多标题里的多半是泛称
_TITLE_REVIEW_MAX_TEXTS = 60
_TITLE_CJK_SHARED_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]{2,}")


def _is_title_like(source: str, kinds: set[str]) -> bool:
    text = str(source or "").strip()
    if not text or "\n" in text or len(text) > _TITLE_MAX_CHARS:
        return False
    if kinds & set(_HEADER_FOOTER_KINDS):
        return True
    if "paragraph" not in kinds or text.endswith(_TITLE_SENTENCE_END) or text.startswith(_TITLE_BULLETS):
        return False
    if _CJK_RE.search(text):
        return len(_HAN_RE.findall(text)) <= _TITLE_MAX_CJK
    return 1 <= len(_WORD_TOKEN_RE.findall(text)) <= _TITLE_MAX_WORDS


def _title_content_words(source: str) -> set[str]:
    """标题里可以拿来比对的词：拉丁文字取四个字母以上的实词（去掉复数 s/x），中文取两字以上的连续汉字。"""
    folded = _fold_for_terms(source)
    words = set()
    for token in _WORD_TOKEN_RE.findall(folded):
        token = token.split("'")[-1]
        if len(token) < 4 or token in _LATIN_STOP:
            continue
        if len(token) >= 5 and token[-1] in "sx":
            token = token[:-1]
        words.add(token)
    return words


def _cjk_shared_words(titles: list[str]) -> dict[str, set[str]]:
    """中文标题之间共有的、两个字以上的连续汉字（只留最长的那种说法）。"""
    pieces: dict[str, set[str]] = {}
    for source in titles:
        found = set()
        for run in _TITLE_CJK_SHARED_RE.findall(source):
            for start in range(len(run)):
                for end in range(start + 2, min(len(run), start + 8) + 1):
                    found.add(run[start:end])
        for piece in found:
            pieces.setdefault(piece, set()).add(source)
    shared = {piece: sources for piece, sources in pieces.items() if len(sources) >= 2 and _cjk_ok(piece)}
    return {
        piece: sources
        for piece, sources in shared.items()
        if not any(piece != other and piece in other and shared[other] == sources for other in shared)
    }


def _title_term_groups(
    global_translations: dict[str, str],
    segment_locations: dict[str, list[dict]],
    *,
    skip: Callable[[str], bool] = lambda _source: False,
) -> dict[str, list[str]]:
    """{共同的原文词: [含这个词的标题类原文]}，只收至少两句、译文可以整句替换的。"""
    titles = []
    # 按在文档里出现的先后排（segment_locations 按抽取顺序记录），模型看到的就是从上到下的标题。
    for source in [*segment_locations, *(key for key in global_translations if key not in segment_locations)]:
        value = global_translations.get(source)
        translation = str(value or "").strip()
        if not translation or is_replace_translation(value) or translation == source.strip() or skip(source):
            continue
        kinds = {str(item.get("kind") or "") for item in segment_locations.get(source) or ()}
        if _is_title_like(source, kinds):
            titles.append(source)
    groups: dict[str, set[str]] = {}
    for source in titles:
        for word in _title_content_words(source):
            groups.setdefault(word, set()).add(source)
    groups.update(_cjk_shared_words([source for source in titles if _CJK_RE.search(source)]))
    kept = {
        word: sorted(sources, key=titles.index)
        for word, sources in groups.items()
        if 2 <= len(sources) <= _TITLE_WORD_MAX_TEXTS
    }
    # 词的先后也按标题在文档里的先后定：中文共有词是从集合里取的，不排序的话每次运行顺序都不同，
    # 发给模型的标题顺序、超过上限时留下哪几组也跟着变（同一份文件两次翻译请求不一样）。
    return dict(sorted(kept.items(), key=lambda item: ([titles.index(source) for source in item[1]], item[0])))


def _build_title_review_prompt(target_lang: str) -> str:
    return (
        "你是翻译审校助手。下面是同一份文档里的大标题、小标题和页眉页脚，以及它们的译文"
        f"（目标语言：{target_lang}）。它们分在不同批次翻译，同一个原文词可能被译成了不同的说法，"
        "或者用错了意思。请结合文档说明检查：\n"
        "1. 「共同的词」在这几句里指同一件事时，译法要一致，选最符合文档领域的说法；"
        "确实指不同的事时可以不同。\n"
        "2. 译文用错了意思，或有明显的错字、重复字的，改正。\n"
        "3. 其余内容不要改：编号、数字和标点格式保持原样，不要增删内容。\n"
        "4. 没有问题的句子不要返回，拿不准就不改。\n"
        "只输出一个 JSON 对象，不要输出 markdown 或解释文字。格式："
        '{"changes":[{"id":编号,"translation":"修改后的完整译文"}]}；没有要改的输出 {"changes":[]}。'
    )


def _title_review_change_ok(
    source: str, previous: str, candidate: str, *, source_lang: str, target_lang: str
) -> bool:
    candidate = candidate.strip()
    if not candidate or candidate == previous.strip() or "\n" in candidate:
        return False
    if _DIGIT_RUN_RE.findall(candidate) != _DIGIT_RUN_RE.findall(previous):
        return False
    return _evaluate_word_translation(
        source, candidate, source_lang=source_lang, target_lang=target_lang, allow_recovery=True
    ).accepted


# 「短文字」：两到六个词（中日韩文字三到十五个字）、不带数字、不跨行的一句话。
_SHORT_TEXT_MAX_CHARS = 60
_SHORT_TEXT_MAX_OCCURRENCES = 5  # 出现在更多段落里的多半是泛称，交给「统一用词」
_SHORT_TEXT_MAX_RETRIES = 30
_WORD_TOKEN_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")
_CJK_SHORT_RE = re.compile(r"^[\u3400-\u4dbf\u4e00-\u9fff]{3,15}$")
_TERM_EDGE_PUNCT = " \t.,;:!?。，；：！？、·•-–—\"'“”‘’«»()（）[]【】"


def _fold_for_terms(text: str) -> str:
    folded = unicodedata.normalize("NFC", str(text or "")).replace("’", "'").replace("‘", "'").casefold()
    return re.sub(r"\s+", " ", folded).strip()


def _short_text_key(source: str) -> str:
    """能当「一句短文字」比对的原文，返回比对用的写法；不能的返回空串。"""
    text = str(source or "").strip()
    if not text or "\n" in text or len(text) > _SHORT_TEXT_MAX_CHARS or re.search(r"\d", text):
        return ""
    folded = _fold_for_terms(text).strip(_TERM_EDGE_PUNCT)
    if _CJK_SHORT_RE.match(folded):
        return folded
    tokens = _WORD_TOKEN_RE.findall(folded)
    if not 2 <= len(tokens) <= 6 or _CJK_RE.search(folded):
        return ""
    return folded


def _short_text_term_conflicts(global_translations: dict[str, str]) -> dict[str, list[tuple[str, str]]]:
    """{段落原文: [(其中整句出现的短文字, 那句短文字的译文)]}，只收译文里没用上那句译法的段落。"""
    values = {
        source: str(value).strip()
        for source, value in global_translations.items()
        if value and not is_replace_translation(value) and str(value).strip() != source.strip()
    }
    shorts = {}
    for source, translation in values.items():
        key = _short_text_key(source)
        target = translation.strip(_TERM_EDGE_PUNCT)
        if key and target and "\n" not in target:
            shorts[source] = (key, target)
    if not shorts:
        return {}
    folded_sources = {source: _fold_for_terms(source) for source in values}
    conflicts: dict[str, list[tuple[str, str]]] = {}
    for short, (key, target) in shorts.items():
        if _CJK_SHORT_RE.match(key):
            pattern = re.compile(re.escape(key))
        else:
            pattern = re.compile(rf"(?<!\w){re.escape(key)}(?!\w)")
        containing = [
            source for source, folded in folded_sources.items()
            if source != short and len(folded) > len(key) and pattern.search(folded)
        ]
        if not containing or len(containing) > _SHORT_TEXT_MAX_OCCURRENCES:
            continue
        folded_target = _fold_for_terms(target)
        for source in containing:
            if folded_target not in _fold_for_terms(values[source]):
                conflicts.setdefault(source, []).append((short.strip(), target))
    return dict(list(conflicts.items())[:_SHORT_TEXT_MAX_RETRIES])


def _uses_short_text_terms(candidate: str, terms: list[tuple[str, str]], *, previous: str) -> bool:
    folded = _fold_for_terms(candidate)
    if not all(_fold_for_terms(target) in folded for _source, target in terms):
        return False
    # 表格里的多行格子，重译不能把行数改了
    return len(_nonblank_lines(candidate)) == len(_nonblank_lines(previous))


def _build_term_unify_prompt(retry_prompt: str, terms: list[tuple[str, str]]) -> str:
    pairs = "；".join(f"「{source}」已译作「{target}」" for source, target in terms)
    return (
        f"{retry_prompt}\n"
        f"{prompt_v2.retry_item()}统一译法：本文档里{pairs}。本段中的这些原文必须用同样的译法（大小写可随句子调整），"
        "其余内容照常完整翻译。"
    )


def _build_cell_lines_retry_prompt(retry_prompt: str, line_count: int) -> str:
    return (
        f"{retry_prompt}\n"
        f"{prompt_v2.retry_item()}当前输入是表格的一格，原文共 {line_count} 行（以换行分隔）。译文必须正好 {line_count} 行，"
        "按顺序一行对一行：不要把一行拆成几行，也不要把几行并成一行；原文同一行里有几个条目"
        "（例如两个「•」），译文也留在同一行。"
    )


def _build_word_batch_prompt(system_prompt: str) -> str:
    if prompt_v2.on():
        return system_prompt  # 逐条对应、数字照原文已经在共用规则里
    # 带编号返回（工作包 2b）：返回的是编号对照，不说「数组长度」。
    items = (
        "2. 必须完整翻译每个词条，不能跳过、合并、摘要或只翻译前半段。\n"
        "3. 每个编号都要返回它自己那一条的完整译文，一条对一条。\n"
    )
    return (
        f"{system_prompt}\n\n"
        "Word 文档段落翻译规则：\n"
        "1. 当前输入来自 Word 正文段落或表格单元格，通常比 Excel 单元格更长。\n"
        + items
        + "4. 必须完整保留原文中的数字、负号、小数、单位、钢筋规格、强度等级和轴线编号。"
    ).strip()


def _build_word_retry_prompt(system_prompt: str) -> str:
    if prompt_v2.on():
        return append_batch_block(system_prompt, prompt_v2.WORD_RETRY)
    return (
        f"{system_prompt}\n\n"
        "Word 文档段落重试规则：\n"
        "1. 当前输入是 Word 正文中的完整段落，不是 Excel 短单元格。\n"
        "2. 必须返回目标语言译文，不能返回空字符串，也不能原样返回原文（专有名词、型号、公式等按惯例不译的除外）。\n"
        "3. 必须完整保留原文中的所有数字、负号、小数、单位、钢筋规格、强度等级和轴线编号。\n"
        "4. 不要省略任何参数；若句子很长，也要完整翻译整段。"
    ).strip()


def _remember_segment_locations(
    segment_locations: dict[str, list[dict]],
    file_name: str,
    segments,
) -> None:
    for segment in segments:
        segment_locations.setdefault(segment.source, []).append(
            {
                "file": file_name,
                "kind": segment.kind,
                "location": segment.location,
                "location_label": _format_location_label(segment.location),
                "section_path": segment.section_path or "正文",
                "snippet": _build_source_excerpt(segment.source),
            }
        )


def _remember_coverage_unit_locations(
    segment_locations: dict[str, list[dict]],
    file_name: str,
    units,
) -> None:
    for unit in units:
        source = str(unit.source_text or "").strip()
        if not source:
            continue
        segment_locations.setdefault(source, []).append(
            {
                "file": file_name,
                "kind": unit.kind,
                "location": unit.location,
                "cell_numbering": "document",
                "location_label": _format_location_label(unit.location),
                "section_path": unit.section_path or "正文",
                "snippet": _build_source_excerpt(source),
            }
        )


def _word_output_mode(word_output) -> str:
    """Word 的输出方式换成统一核心的说法（仅译文 / 双语对照）。"""
    from translator_adapter import MODE_BILINGUAL, MODE_TRANSLATION_ONLY

    return MODE_TRANSLATION_ONLY if word_output.output_translation_only else MODE_BILINGUAL


class _WordCoreShell:
    """统一核心（``TaskScopeShell``）眼里的 Word 执行器（工作包 5.3）。

    格式才知道的事（原文先后、各文件的语言、段落出现在哪）和还没搬进核心的几步（送模型和恢复池、
    残留修复、短句统一用词、标题用词复查、全文审校、页码统一、表格一格对行、标题归一、排印、关键
    信息核对、存记忆库）都在这里接到执行器原来的方法上，参数和接入前一样。恢复池记下的几类段落
    （复查后采用、保留原文、原文占位）和执行器共用同一组集合，写回和收尾照旧读。
    """

    label = "Word"
    fmt = "word"

    def __init__(self, runner: WordTaskRunner, job: TaskJob, **task: Any) -> None:
        self.runner = runner
        self.job = job
        self.engine = task["engine"]
        self.settings = task["settings"]
        self.target_lang = task["target_lang"]
        self.source_lang = task["source_lang"]
        self.auto_source = task["auto_source_lang"]
        self.lang_pair = task["lang_pair"]
        self.smart_mode = task["smart_mode"]
        self.stop_event = runner._stop_event
        self.phase_total = task["phase_total"]
        self.concurrency = task["concurrency"]
        self.max_len = task["max_len"]
        self.api_scheduler = task["api_scheduler"]
        self.batch_sizer = task["batch_sizer"]
        self.model_config = task["model_config"]
        self.strong_retry = task["strong_retry"]
        self.process_paths = task["process_paths"]
        self.file_texts = task["file_texts"]
        self.segment_locations = task["segment_locations"]
        self.file_language_preflights = task["file_language_preflights"]
        self.text_source_candidates = task["text_source_candidates"]
        self.word_batch_stats = task["word_batch_stats"]
        self.model_source_results = task["model_source_results"]
        self.model_source_results_lock = task["model_source_results_lock"]
        self.model_answered_sources = task["model_answered_sources"]
        self.already_target_sources = task["already_target_sources"]
        self.recovery_review_sources = task["recovery_review_sources"]
        self.identity_fallback_sources = task["identity_fallback_sources"]
        self.unresolved_review_sources = task["unresolved_review_sources"]
        self.note_stop = task["note_stop"]
        self.note_stop_without_discarding = task["note_stop_without_discarding"]
        self.on_recovery_pool = task["on_recovery_pool"]
        #: 恢复池的结果（送模型之后才有；没走到时是执行器给的空结果）。
        self.recovery_outcome: _WordRecoveryOutcome = task["recovery_outcome"]
        #: 残留体检后仍要人看的段落（写回时用）。
        self.still_needs_review: Any = set()

    # ── 任务级 ──
    def log(self, level: str, message: str) -> None:
        self.runner._log(level, message)

    def status(self, text: str) -> None:
        self.runner._queue.put(StatusMsg(phase_desc=f"状态：[阶段 2/{self.phase_total}] {text}"))

    def mark(self, source: str, kind: str) -> None:
        # Word 的底色只有「译文没出来」「原文本身可疑」两种，由执行器自己那几步打（见
        # tests/test_review_marking_policy.py）；登记表里会调到这里的两条（R5.11、R5.8）Word 不用。
        raise AssertionError(f"Word 的需复核底色由执行器打，统一核心不直接标：{kind}")

    def _repair_concurrency(self) -> int:
        # 补译、重译按翻译的并发设置同时发；本地引擎的并发交给引擎自己。
        return self.concurrency if not settings_runs_locally(self.settings) else 1

    def _marks_engine(self, job: TaskJob):
        """记忆库词条包在最外层，里面是带段内格式标记的引擎（有这类段落时）。"""
        return job.term_session.wrap(self.runner._inline_mark_engine or self.engine)

    # ── 格式才知道的事 ──
    def labels(self, job: TaskJob) -> frozenset[str]:
        # 取文字时每处出现都记了类型（正文段落、表格格子、页眉页脚……），换成全应用那一张词表的叫法。
        return frozenset(
            normalize_label(item.get("kind"))
            for locations in self.segment_locations.values()
            for item in locations or ()
        )

    def build_order(self, job: TaskJob) -> None:
        runner = self.runner
        # 有序组批（工作包 2a）：待译段落按文档里的先后排，分批不跨文件、
        # 尽量不跨章节和表格。上下文包（工作包 3a）：读章节时顺带记下标题路径和表头，每批请求附上。
        job.context_pack = ContextPack()
        runner._context_pack = job.context_pack
        job.unit_order = runner._build_unit_order(
            process_paths=self.process_paths,
            file_texts=self.file_texts,
            segment_locations=self.segment_locations,
            context_pack=job.context_pack,
        )
        logger.info(f"[上下文包] Word：{job.context_pack.summary()}")

    def memory_pairs(self, job: TaskJob) -> dict[str, set[str]]:
        # 记忆库按「文件预检 → 这个文件的文字 → 实际语言对」查，和 Excel 一样：整个任务的词池拿每个
        # 语言对都去查，zh 文件里的一段会撞上别的原文语言下存的词条（同一串字在两种语言里意思不同）。
        normal_text_set = set(job.normal)
        pairs: dict[str, set[str]] = {}
        if self.auto_source:
            for file_item, text_set in zip(self.runner._files, self.file_texts):
                result = self.file_language_preflights.get(str(file_item.path))
                allowed_pairs = set(result.tm_lang_pairs(self.target_lang)) if result is not None else set()
                for text in text_set:
                    if text in normal_text_set and allowed_pairs:
                        pairs.setdefault(text, set()).update(allowed_pairs)
        elif self.lang_pair:
            pairs = {text: {self.lang_pair} for text in job.normal}
        return pairs

    def open_term_session(self, job: TaskJob):
        runner = self.runner
        session = TaskTermSession(
            self.settings.tm,
            target_lang=self.target_lang,
            smart_mode=self.smart_mode,
            file_paths=runner._term_file_paths or [item.path for item in runner._files],
            log=runner._log,
            task_id=runner.task_id,
        )
        runner._term_session = session
        runner._term_pair_for_text = self.term_pair_for_text
        return session

    def term_pair_for_text(self, text: str) -> str | None:
        """这段原文存进记忆库时用哪个语言对（R9.6）：只有一个候选就用它，否则按模型报的原文语言。"""
        pairs = self.job.memory_pairs.get(text) or set()
        if len(pairs) == 1:
            return next(iter(pairs))
        with self.model_source_results_lock:
            reported = {
                item.source_lang
                for item in self.model_source_results.get(text, ())
                if item.tm_eligible and item.source_lang
            }
        if len(reported) == 1:
            return build_lang_pair(self.target_lang, source_lang=next(iter(reported)))
        return self.lang_pair or None

    def report_memory(self, job: TaskJob) -> None:
        runner = self.runner
        runner._log(
            "INFO",
            f"记忆库已有译文 {job.tm_hit_count} 处，需要模型翻译 {len(job.misses)} 处，"
            f"夹杂多种语言 {len(job.mixed)} 处",
        )
        runner._task_logger.global_tm_result(hits=job.tm_hit_count, misses=job.api_call_count)
        runner._translate_progress.report("batches", 0 if job.api_call_count else 1, max(job.api_call_count, 1))

    # ── 还没搬进核心的几步 ──
    def translate(self, job: TaskJob) -> None:
        job.api_translations, self.recovery_outcome = self.runner._translate_with_model(
            already_target_sources=self.already_target_sources,
            api_call_count=job.api_call_count,
            api_scheduler=self.api_scheduler,
            auto_source_lang=self.auto_source,
            batch_sizer=self.batch_sizer,
            concurrency=self.concurrency,
            context_pack=job.context_pack,
            engine=job.engine_for_model(self.engine),
            file_texts=self.file_texts,
            hits=job.hits,
            identity_fallback_sources=self.identity_fallback_sources,
            misses=job.misses,
            mixed_texts=job.mixed,
            model_answered_sources=self.model_answered_sources,
            model_config=self.model_config,
            model_source_results=self.model_source_results,
            model_source_results_lock=self.model_source_results_lock,
            note_stop=self.note_stop,
            note_stop_without_discarding=self.note_stop_without_discarding,
            on_recovery_pool=self.on_recovery_pool,
            phase_total=self.phase_total,
            quality_issues=job.issues,
            recovery_outcome=self.recovery_outcome,
            recovery_review_sources=self.recovery_review_sources,
            review_marks=job.marks,
            segment_locations=self.segment_locations,
            settings=self.settings,
            source_lang=self.source_lang,
            strong_retry=self.strong_retry,
            system_prompt=job.prompt,
            target_lang=self.target_lang,
            term_session=job.term_session,
            unit_order=job.unit_order,
            unresolved_review_sources=self.unresolved_review_sources,
            word_batch_stats=self.word_batch_stats,
        )

    def progress(self, stage: str, done: int, total: int) -> None:
        self.runner._translate_progress.report(stage, done, total)

    def repair_concurrency(self) -> int:
        return self._repair_concurrency()

    @property
    def scheduler(self):
        return self.api_scheduler

    def amount_review(self) -> AmountReview:
        return AmountReview(
            self.engine,
            source_lang=self.source_lang,
            target_lang=self.target_lang,
            api_scheduler=self.scheduler,
            should_stop=self.stop_event.is_set,
            concurrency=self.repair_concurrency(),
            reason_lang=str(getattr(self.settings, "ui_language", "zh") or "zh"),
        )

    def report_residuals(self, job: TaskJob, outcome: ResidualRepairOutcome) -> None:
        self.still_needs_review = outcome.still_needs_review
        self.runner._report_residuals(
            outcome, quality_issues=job.issues, review_marks=job.marks, segment_locations=self.segment_locations
        )

    def unify_short_terms(self, job: TaskJob) -> None:
        self.runner._unify_short_text_terms(
            engine=self._marks_engine(job),
            global_translations=job.translations,
            system_prompt=job.prompt,
            target_lang=self.target_lang,
            source_lang=self.source_lang,
            api_scheduler=self.api_scheduler,
            concurrency=self._repair_concurrency(),
        )

    def review_title_terms(self, job: TaskJob) -> None:
        self.runner._review_title_terms(
            engine=self.engine,
            global_translations=job.translations,
            segment_locations=self.segment_locations,
            document_note=job.profile,
            target_lang=self.target_lang,
            source_lang=self.source_lang,
            api_scheduler=self.api_scheduler,
        )

    def full_review(self, job: TaskJob) -> None:
        self.runner._full_review(
            engine=self.engine,
            global_translations=job.translations,
            unit_order=job.unit_order,
            segment_locations=self.segment_locations,
            readonly=set(job.hits),
            skip=self.unresolved_review_sources | self.identity_fallback_sources | set(job.marks),
            term_session=job.term_session,
            document_note=job.profile,
            system_prompt=job.prompt,
            target_lang=self.target_lang,
            source_lang=self.source_lang,
            api_scheduler=self.api_scheduler,
            concurrency=self._repair_concurrency(),
            reason_lang=str(getattr(self.settings, "ui_language", "zh") or "zh"),
            quality_issues=job.issues,
        )

    def unify_page_numbers(self, job: TaskJob) -> None:
        numbered_fills = _numbered_header_footer_fills(job.translations, self.segment_locations)
        if numbered_fills:
            job.translations.update(numbered_fills)
            self.runner._log_relayed("INFO", f"页眉页脚：{len(numbered_fills)} 行页码已按第一页的写法统一。")
        else:
            logger.info("Word 页眉页脚页码：没有需要统一写法的行")

    def realign_cell_lines(self, job: TaskJob) -> None:
        self.runner._realign_cell_lines(
            engine=self._marks_engine(job),
            judge_engine=self.engine,
            global_translations=job.translations,
            segment_locations=self.segment_locations,
            review_marks=job.marks,
            system_prompt=job.prompt,
            target_lang=self.target_lang,
            source_lang=self.source_lang,
            api_scheduler=self.api_scheduler,
            concurrency=self._repair_concurrency(),
            translation_only=self.settings.word_output.output_translation_only,
        )

    def heading_style(self, job: TaskJob) -> str | None:
        return self.runner._normalize_heading_style(
            global_translations=job.translations,
            quality_issues=job.issues,
            segment_locations=self.segment_locations,
            target_lang=self.target_lang,
        )

    def typography(self, job: TaskJob) -> None:
        self.runner._apply_typography(job.translations, target_lang=self.target_lang, skip=set(job.hits))

    def record_key_info(self, job: TaskJob, found: Mapping[str, Sequence[KeyInfoIssue]]) -> None:
        self.runner._record_key_info(
            found,
            review_marks=job.marks,
            quality_issues=job.issues,
            segment_locations=self.segment_locations,
            no_tm_sources=self.recovery_review_sources,
        )

    def store_sentences(self, job: TaskJob) -> None:
        self.runner._store_final_translations_in_tm(
            api_translations=job.api_translations,
            auto_source_lang=self.auto_source,
            engine=self.engine,
            global_translations=job.translations,
            heading_majority=job.heading_majority,
            lang_pair=self.lang_pair,
            max_len=self.max_len,
            mixed_texts=job.mixed,
            model_source_results=self.model_source_results,
            quality_issues=job.issues,
            recovery_review_sources=self.recovery_review_sources,
            residual_result=job.residual,
            target_lang=self.target_lang,
            text_source_candidates=self.text_source_candidates,
            unresolved_review_sources=self.unresolved_review_sources,
        )

    def kept_out_of_memory(self) -> frozenset[str]:
        return frozenset(self.recovery_review_sources | self.unresolved_review_sources)

    def occurrence_counts(self, job: TaskJob) -> dict[str, int]:
        return {source: len(self.segment_locations.get(source) or ()) for source in job.misses}

    def place_marks(self, job: TaskJob) -> None:
        # Word 在写回那一步的入口闸之后补段内格式标记（没有可写的内容时不发请求），登记表不会走到这里。
        raise AssertionError("Word 的段内格式标记在写回前补，不在统一核心里补")

