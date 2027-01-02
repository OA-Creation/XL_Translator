"""Word translation (.docx / .doc)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from api.surfaces.base import (
    PHASE_READ,
    PHASE_TRANSLATE,
    PHASE_WRITE,
    RunnerRequest,
    Surface,
    file_format,
    require_target_lang,
    require_translation_model,
    suffixes,
)
from api.task_contracts import REASON_NEEDS_CONFIRMATION, Runner, TaskInputError, TaskOptions
from core.word_converter import (
    SUPPORTED_WORD_SUFFIXES,
    get_local_word_automation_availability as _native_word_automation_availability,
    libreoffice_doc_conversion_available,
)
from core.source_stats import ScanBudget
from settings import AppSettings


def get_local_word_automation_availability() -> tuple[bool, str]:
    """本机 .doc 无损转换可用性：优先 Microsoft Word，其次自动回退 LibreOffice 无头转换。"""
    available, reason = _native_word_automation_availability()
    if available:
        return True, reason
    if libreoffice_doc_conversion_available():
        return True, "已检测到本机 LibreOffice，将静默转换为 .docx。"
    return False, reason


def _word_rate_snapshot(settings: AppSettings) -> dict[str, object]:
    """任务开始时 Word 实际用的速率与重试（翻译参数 → Word，默认值已代入）。"""
    from core.surface_rate import RATE_FIELDS, resolve_surface_rate

    rate = resolve_surface_rate(settings, "word")
    return {field: getattr(rate, field) for field in RATE_FIELDS}


class WordSurface(Surface):
    key = "word"
    label = "Word translation"
    page_key = "word_translate"
    uses_translation_memory = True
    target_lang_setting = "per_surface"
    domain_preset_in_snapshot = True
    display_label = {"zh": "Word 文档", "en": "Word documents", "fr": "Documents Word"}
    file_noun = {"zh": "文档", "en": "documents", "fr": "documents"}
    icon = "word"
    file_extensions = suffixes(SUPPORTED_WORD_SUFFIXES)
    output_bilingual = True
    output_translation_only = True
    # 读取文件 / 翻译 / 生成文件。时间几乎都花在等模型上，所以「翻译」占大头（它
    # 包含识别语言、单段重试和复查、补译）；生成文件可能要调 Word / LibreOffice
    # 处理编号，比读取多留一些。
    phase_weights = (5, 80, 15)
    phase_names = (PHASE_READ, PHASE_TRANSLATE, PHASE_WRITE)

    def scan(self, root: Path, options: TaskOptions, *, selected_paths=None) -> list[Any]:
        from core.word_document import scan_word_path, word_scan_budget  # 用到时再加载（工作包 1.9）

        # 点开始时只列文件（数过的直接用记住的结果），任务自己会读每份文档。
        return scan_word_path(root, budget=word_scan_budget(list_only=True))

    def scan_sources(self, root: Path, request: Any, budget: ScanBudget | None = None) -> Any:
        from core.word_document import scan_word_sources  # 用到时再加载（工作包 1.9）

        return scan_word_sources(root, budget=budget)

    def scan_budget(self, *, list_only: bool = False) -> ScanBudget | None:
        from core.word_document import word_scan_budget  # 用到时再加载（工作包 1.9）

        return word_scan_budget(list_only=list_only)

    def validate_preflight(
        self, *, files: list[Any], settings: AppSettings, options: TaskOptions
    ) -> None:
        """Fail Word startup before allocating a task for known bad input.

        A selected legacy document is never silently routed through a
        compatibility converter.  The task either has a native Word path or a
        task-level, explicit ``allow_doc_fallback`` confirmation captured in
        its frozen snapshot.
        """
        require_target_lang(settings.target_lang, "Word")
        require_translation_model(settings)
        doc_files = [item for item in files if file_format(item) == "doc"]
        if not doc_files or options.allow_doc_fallback:
            return
        available, _reason = get_local_word_automation_availability()
        if available:
            return
        raise TaskInputError(
            f"检测到 {len(doc_files)} 个 .doc 文件，本机未找到 Microsoft Word 或 LibreOffice。"
            "建议安装 Word / LibreOffice 或先另存为 .docx 后翻译；"
            "也可确认兼容转换（版式、域和图文可能略有变化）。",
            reason=REASON_NEEDS_CONFIRMATION,
            accept={"allow_doc_fallback": True},
        )

    def snapshot(
        self, *, settings: AppSettings, files: list[Any], options: TaskOptions
    ) -> dict[str, object]:
        return {
            "word_output": settings.word_output.model_dump(mode="json"),
            "rate": _word_rate_snapshot(settings),
            "word_review": settings.word_review.model_dump(mode="json"),
            "word_conversion": settings.word_conversion.model_dump(mode="json"),
            "tm": {"max_len": settings.tm.max_len},
            "doc_conversion_mode": options.doc_conversion_mode,
            "selected_file_count": len(files),
            "doc_file_count": sum(1 for item in files if file_format(item) == "doc"),
        }

    def saved_request_defaults(self, settings: AppSettings, *, target_lang: str) -> dict[str, Any]:
        # 「保护封面和目录」不存进设置，页面每次打开都是开着的（WORD_TOGGLES 的 default）。
        return {"protect_front_matter": True}

    def build_runner(self, request: RunnerRequest) -> Runner:
        from core.word_task_runner import WordTaskRunner  # 用到时再加载（工作包 1.9）

        options = request.options
        allow_doc_fallback = bool(options.allow_doc_fallback)
        has_doc = any(file_format(item) == "doc" for item in request.files)
        if has_doc and not allow_doc_fallback:
            native_ok, _ = _native_word_automation_availability()
            if not native_ok and libreoffice_doc_conversion_available():
                # 本机无 Word 但有 LibreOffice：静默走 LibreOffice 无头无损转换。
                allow_doc_fallback = True
        return WordTaskRunner(
            request.files,
            request.settings,
            source_root=request.source_root,
            source_lang=request.source_lang,
            key_overrides=request.key_overrides,
            untranslated_only=options.untranslated_only,
            protect_front_matter=options.protect_front_matter,
            translate_headers_footers=options.translate_headers_footers,
            allow_doc_fallback=allow_doc_fallback,
            api_scheduler=request.api_schedulers.get("translation"),
            resume_output_dir=options.resume_output_dir,
            batch_output_dir=options.batch_output_dir,
            revision_mode=options.revision_mode,
            connection_chain=tuple(request.connection_chains.get("translation") or ()),
        )
