"""Types shared by the task manager and the surface definitions.

``api.surfaces`` describes each translation page; ``api.task_manager`` runs
the tasks.  Both need the runner protocol, the task errors and the start
options, so they live here; ``api.task_manager`` re-exports all of them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol


class Runner(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...

    def needs_poll(self) -> bool: ...

    def get_message(self, timeout: float = 0.05) -> Any: ...


class TaskNotFoundError(KeyError):
    """Raised when a task ID does not belong to this sidecar."""


class TaskConflictError(RuntimeError):
    """Raised when the scheduler cannot admit a candidate task."""

    def __init__(self, message: str, *, reason: str = "conflict") -> None:
        super().__init__(message)
        self.reason = reason


class TaskInputError(ValueError):
    """Raised when a source path has no usable files for the selected surface.

    ``accept`` marks a stop the user may step past (the window shows it with
    「仍要继续」): the request fields that, sent again, say "yes, continue".
    A caller without the window – the command line, MCP – reads them from the
    error body instead of matching the sentence.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str = "invalid_input",
        accept: Mapping[str, bool] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.accept = dict(accept) if accept else None


#: ``reason`` of a stop the user may step past by confirming (see ``TaskInputError.accept``).
REASON_NEEDS_CONFIRMATION = "needs_confirmation"


# 模型还没配好时的拦截原因（随错误响应的 reason 一起给界面）。界面认出这几个就在
# 弹窗里放「去设置」，直接带到「设置 › 模型服务」里对应的角色，而不是只有「知道了」。
REASON_TRANSLATION_MODEL_MISSING = "translation_model_missing"
REASON_IMAGE_MODEL_MISSING = "image_model_missing"
REASON_PDF_REVIEW_MODEL_MISSING = "pdf_review_model_missing"
# 逐页审核开着，但审核模型不能识别图片（实测拒收）/ 图片多半没送到模型（回了话却没读出
# 测试图里的字）。界面认这两个开「本次不审核，直接开始」的弹窗（core/image_input_check.py）。
REASON_PDF_REVIEW_NO_IMAGE_INPUT = "pdf_review_no_image_input"
REASON_PDF_REVIEW_IMAGE_UNSEEN = "pdf_review_image_unseen"
# 按页自动选择里有页要用「PDF 处理组件」（原位替换、转 Word），本机没装。界面认它开带「去安装」的弹窗。
REASON_PDF_COMPONENT_MISSING = "pdf_component_missing"
# 同上，但图像翻译模型也没设置：出路是去装组件，或去设置图像模型后这次全部用图像翻译。
REASON_PDF_COMPONENT_MISSING_NO_IMAGE = "pdf_component_missing_no_image"


@dataclass(frozen=True)
class TaskOptions:
    untranslated_only: bool = False
    protect_front_matter: bool = False
    translate_headers_footers: bool = False
    # 未接受的修订怎么处理：skip（默认，保持原文）或 translate（连修订一起翻，标记保留）。
    # 旧客户端不带这个字段，缺省必须是 skip——不能因为少一个字段就改动修订里的原文。
    revision_mode: str = "skip"
    allow_xls_fallback: bool = False
    allow_doc_fallback: bool = False
    include_images: bool = False
    source_lang: str | None = None
    target_lang: str | None = None
    allow_known_review_failure: bool = False
    # 「本次不审核，直接开始」：这一次任务关掉逐页审核，设置里的开关不动。
    allow_skip_pdf_review: bool = False
    # 「我的规则 · 本次使用」：关掉时这一次任务不用用户规则（core.user_rules）。
    use_user_rules: bool = True
    # 旧的「仍然开始」：要用组件的页改用保底方式。不再放行（maple 2026-12-03）；字段留着，
    # 旧界面传来也不报错。
    allow_missing_pdf_component: bool = False
    # 缺「PDF 处理组件」时「用图像翻译继续」：这一次任务的翻译方式改成全部用图像翻译，
    # 设置里的翻译方式不动（maple 2026-12-03）。
    pdf_image_route_once: bool = False
    lang_pair: str | None = None
    # 记忆库任务做哪件事：clean（清洗，默认）、conflicts（一键让模型裁决待裁决冲突）
    # 或 checkup（记忆库体检）。
    tm_job: str = "clean"
    # 体检：也检查手动维护的条目（只出建议、默认不勾）；只查新增或改过的条目。
    tm_include_manual: bool = False
    tm_only_new: bool = True
    # 「接着上次继续」时上一次任务的输出目录；runner 只读它，不往里写。
    resume_output_dir: str | None = None
    # 「翻译」页一键开始的一批任务共用的输出文件夹（批量接口建好后填进来）。设了它，
    # runner 不再自己新建「…_翻译输出_时间」，几种类型的结果写进同一个文件夹。
    batch_output_dir: str | None = None
    # CAD-only task settings. These are deliberately separate from the
    # document output suffix settings: CAD always creates a sibling output
    # file/directory and never exposes a filename-suffix option.
    cad_output_dir: str | None = None
    cad_use_terminology: bool = True
    cad_keep_work_dxf: bool = False
    cad_copy_related_files: bool = False
    cad_verify_roundtrip: bool = True
    cad_scan_replacement_chars: bool = True
    cad_include_block_text: bool = True
    cad_glossary_path: str | None = None
    cad_use_memory: bool = True
    cad_check_entity_counts: bool = True
    cad_scan_residual: bool = True
    cad_translate_output_filename: bool = False
    # 译文排版、显示模式、锁定名单、译文字体（对应设置里的 cad_output.*）。
    cad_fit_layout: bool = True
    # 不传时按目标语言取默认（core.cad_layout.default_fit_settings：中文 1.0/0.4，其他 0.7/0.4）。
    cad_fit_default_scale: float | None = None
    cad_fit_min_scale: float | None = None
    cad_display_mode: str = "translation"
    cad_locked_blocks: str = ""
    cad_locked_layers: str = ""
    cad_translation_font: str = "compatible"
    # DWG 译文图纸的版本：source 跟随原图，或 2018/2013/2010/2007/2004/2000。
    cad_output_version: str = "source"
    # 分栏说明的英文挪到图框外时试图框四边的顺序（逗号分隔，见 core.cad_columns.outside_order）。
    cad_outside_order: str = "below,right,left,above"
    # 双语时只缩英文仍放不下：这一列中文原文也缩一点（见 core.cad_source_shrink）。
    cad_shrink_source: bool = True
    # 分图层（cad_display_mode = layered）时默认显示哪一版、另外两层是否冻结并锁住（见 core.cad_layers）。
    cad_layered_default: str = "bilingual"
    cad_layered_lock_others: bool = False
    # 运行时注册的类型（ext:<id>）自己的开关，键见它的描述符 options；内置页面不用。
    options: Mapping[str, bool | int | float | str] | None = None

    @property
    def xls_conversion_mode(self) -> str:
        return "compatibility" if self.allow_xls_fallback else "high_fidelity"

    @property
    def doc_conversion_mode(self) -> str:
        return "compatibility" if self.allow_doc_fallback else "high_fidelity"
