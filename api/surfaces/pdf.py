"""PDF and image translation (each page redrawn by an image model)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from loguru import logger

from api.surfaces.base import PHASE_READ, PHASE_TRANSLATE, PHASE_WRITE, RunnerRequest, Surface, suffixes
from api.task_contracts import (
    REASON_IMAGE_MODEL_MISSING,
    REASON_PDF_COMPONENT_MISSING,
    REASON_PDF_COMPONENT_MISSING_NO_IMAGE,
    REASON_PDF_REVIEW_IMAGE_UNSEEN,
    REASON_PDF_REVIEW_MODEL_MISSING,
    REASON_PDF_REVIEW_NO_IMAGE_INPUT,
    Runner,
    TaskInputError,
    TaskOptions,
)
from core.connection_pool import allocate_connection
from core.document_terms import make_term_picker
from core.network_wait import waiting_engine, waiting_requests
from core.translation_core.page_job import prepare_page_terms, single_attempt
from core.image_input_check import (
    IMAGE_INPUT_NO,
    IMAGE_INPUT_RESULTS,
    IMAGE_INPUT_UNSEEN,
    IMAGE_INPUT_YES,
    PREFLIGHT_PROBE_TIMEOUT_SECONDS,
    image_input_key,
    image_input_verdict,
    probe_image_input,
    save_image_input_verdict,
)
from core.local_endpoint import settings_runs_locally
from core.language_registry import get_target_lang_display
from core.model_roles import (
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    ModelRoleConfigError,
    list_effective_role_connections,
    provider_supports_capability,
    resolve_effective_model_config,
    review_role_in_use,
    unsupported_capability_message,
)
from core.tm_terms import ORIGIN_MANUAL, TermIndex
from core.formats.pdf.pdf_models import (
    PdfScanResult,
    SOURCE_TYPE_IMAGE,
    SOURCE_TYPE_PDF,
    SUPPORTED_IMAGE_SUFFIXES,
    SUPPORTED_PDF_SUFFIXES,
)
from core.source_stats import ScanBudget
from settings import AppSettings

_PDF_PREFLIGHT_BUDGET_SECONDS = 0.9


def format_pdf_page_composition_summary(
    *,
    total_pages: int,
    text_pages: int,
    drawing_pages: int,
    scan_pages: int,
    image_count: int = 0,
) -> str:
    """将 PDF 页面构成压成普通用户一眼能懂的 1 句人话概况。"""
    parts: list[str] = []
    if text_pages > 0:
        parts.append(f"{text_pages} 页文字页保持排版")
    if drawing_pages > 0:
        parts.append(f"{drawing_pages} 页图纸页原位替换")
    if scan_pages > 0:
        parts.append(f"{scan_pages} 页扫描图页图像重绘")
    if parts:
        shown_total = max(int(total_pages), text_pages + drawing_pages + scan_pages)
        sentence = f"共 {shown_total} 页：{'，'.join(parts)}"
        if image_count > 0:
            sentence += f"，另有 {image_count} 张独立图片图像重绘"
        return sentence
    if total_pages > 0:
        sentence = f"共 {total_pages} 页"
        if image_count > 0:
            sentence += f"，另有 {image_count} 张独立图片图像重绘"
        return sentence
    if image_count > 0:
        return f"共 {image_count} 张图片：图像重绘"
    return ""


def probe_pdf_page_composition(
    items: list[Any],
    *,
    budget_seconds: float = _PDF_PREFLIGHT_BUDGET_SECONDS,
) -> dict[str, Any]:
    """在 1 秒预算内静默统计扫描到的 PDF 页面构成（文字页/图纸页/扫描图页）。"""
    from core.formats.pdf.pdf_routes import count_page_kinds

    pdf_items = [item for item in items if getattr(item, "source_type", SOURCE_TYPE_PDF) == SOURCE_TYPE_PDF]
    image_count = sum(1 for item in items if getattr(item, "source_type", "") == SOURCE_TYPE_IMAGE)
    total_pdf_pages = sum(max(0, int(getattr(item, "page_count", 0) or 0)) for item in pdf_items)
    text_pages = 0
    drawing_pages = 0
    scan_pages = 0
    probed_pdfs = 0
    deadline = time.monotonic() + max(0.05, float(budget_seconds))

    for item in pdf_items:
        if probed_pdfs > 0 and time.monotonic() >= deadline:
            break
        item_path = getattr(item, "path", None)
        if not item_path or not Path(item_path).is_file():
            continue
        try:
            counts = count_page_kinds(item_path)
        except Exception as exc:  # noqa: BLE001 - 损坏或测试桩文件绝不拖垮扫描
            logger.debug(f"[PDF 体检] 统计页面构成失败 {item_path}：{exc!r}")
            continue
        text_pages += int(counts.text)
        drawing_pages += int(counts.drawing)
        scan_pages += int(counts.scan)
        probed_pdfs += 1

    note = (
        format_pdf_page_composition_summary(
            total_pages=total_pdf_pages,
            text_pages=text_pages,
            drawing_pages=drawing_pages,
            scan_pages=scan_pages,
            image_count=image_count,
        )
        if (probed_pdfs > 0 or image_count > 0)
        else ""
    )
    return {
        "text_page_count": text_pages,
        "drawing_page_count": drawing_pages,
        "scan_page_count": scan_pages,
        "probed_pdf_count": probed_pdfs,
        "page_composition_note": note,
        "note": note,
    }



# 逐页审核用不了时给用户的两条出路（界面上是两个按钮）。审核只是核对，跳过不影响译文。
REVIEW_SKIP_CHOICES = (
    "本次可以跳过逐页审核直接开始，译文照常输出；也可以在设置里给统一与复核换一个能看图的模型。"
)

class _PdfPreflightScanResult(PdfScanResult):
    """带 1 秒页面构成人话概况的 PDF 扫描结果，完全兼容既有 PdfScanResult 契约。"""

    @property
    def summary(self) -> dict[str, Any]:
        base: dict[str, Any] = dict(super().summary)
        composition = probe_pdf_page_composition(self.items)
        base.update(composition)
        return base


def _model_config_reason(exc: Exception) -> str:
    """模型设置解析失败的原因：自己写的中文报错原样给，其它异常换成固定一句。"""
    if isinstance(exc, ModelRoleConfigError) and str(exc).strip():
        return str(exc).strip()
    logger.debug(f"[PDF] 解析模型设置失败原始错误：{exc!r}")
    return "请在设置里检查这条连接。"


class PdfSurface(Surface):
    key = "pdf"
    label = "PDF translation"
    page_key = "pdf_translate"
    target_lang_setting = "pdf"
    display_label = {"zh": "PDF 与图片", "en": "PDF & images", "fr": "PDF et images"}
    file_noun = {"zh": "PDF / 图片文件", "en": "PDF / image files", "fr": "fichiers PDF / images"}
    icon = "pdf"
    # 点开始时 task_manager 把勾选的文件传进 scan，只读这几个文件。
    scan_honours_selection = True
    # 图片要在页面上勾选「包含图片」才扫描。
    file_extensions = suffixes((*SUPPORTED_PDF_SUFFIXES, *SUPPORTED_IMAGE_SUFFIXES))
    output_translation_only = True
    # 读取文件 / 翻译 / 生成文件 / 写入报告
    phase_weights = (5, 85, 8, 2)
    phase_names = (
        PHASE_READ,
        PHASE_TRANSLATE,
        PHASE_WRITE,
        {"zh": "写入报告", "en": "Writing report", "fr": "Écriture du rapport"},
    )
    can_pause = True
    pause_mode = "immediate"
    can_resume = True
    can_end_paused = True
    keeps_runner_after_finish = True

    def saved_request_defaults(self, settings: AppSettings, *, target_lang: str) -> dict[str, Any]:
        # 「也翻译图片文件」存在 pdf.include_images。
        return {"include_images": bool(settings.pdf.include_images)}

    def saved_scan_defaults(
        self, settings: AppSettings, *, source_lang: str, target_lang: str
    ) -> dict[str, Any]:
        return {"include_images": bool(settings.pdf.include_images)}

    def scan(self, root: Path, options: TaskOptions, *, selected_paths=None) -> list[Any]:
        from core.formats.pdf.pdf_image_translation import scan_pdf_path, scan_pdf_selected  # 用到时再加载（工作包 1.9）

        if selected_paths and root.is_dir():
            # 点开始时只读勾选的文件，不再把整个来源文件夹重读一遍。
            return scan_pdf_selected(root, selected_paths, include_images=options.include_images)
        return scan_pdf_path(root, include_images=options.include_images)

    # PDF 读取只读页数和每页尺寸，不解析内容（1000 页约 1.7 秒），不设 scan_budget。
    def scan_sources(self, root: Path, request: Any, budget: ScanBudget | None = None) -> Any:
        from core.formats.pdf.pdf_image_translation import scan_pdf_sources  # 用到时再加载（工作包 1.9）

        raw = scan_pdf_sources(root, include_images=request.include_images)
        return _PdfPreflightScanResult(
            root=raw.root,
            include_images=raw.include_images,
            items=list(raw.items),
            skipped=list(raw.skipped),
        )

    def validate_preflight(
        self, *, files: list[Any], settings: AppSettings, options: TaskOptions
    ) -> None:
        """Validate PDF/image-specific settings before allocating a task lease."""
        if options.allow_skip_pdf_review and settings.pdf.review_enabled:
            # 「本次不审核，直接开始」：只改这次任务自己的设置副本，设置里的开关不动。
            settings.pdf.review_level = "off"
        if options.pdf_image_route_once:
            # 缺「PDF 处理组件」时点了「用图像翻译继续」：只改这次任务自己的设置副本，
            # 设置里的翻译方式不动。下面按「全部用图像翻译」照常检查（图像模型必须可用）。
            settings.pdf.translation_route = "image"
        if not files:
            raise TaskInputError("请至少选择一个 PDF 或图片文件。")
        if not str(settings.pdf.target_lang or "").strip():
            raise TaskInputError("请先选择 PDF 与图片翻译的目标语言。")
        if _inplace_enabled(settings):
            try:
                text_model = resolve_effective_model_config(settings, ROLE_TRANSLATION)
            except Exception as exc:  # noqa: BLE001
                raise TaskInputError(
                    f"所选的 PDF 翻译方式要用文本翻译模型，它的设置不可用：{_model_config_reason(exc)}"
                ) from exc
            if not text_model.model:
                raise TaskInputError("所选的 PDF 翻译方式要用文本翻译模型，请先在模型设置里填好它。")
        image_available = True
        try:
            _validate_image_model(settings)
        except TaskInputError:
            # 按页自动选择不一定用到图像模型：没设置也能开始，
            # 需要整页图像翻译的页保留原样，完成后列出来。
            if not _inplace_enabled(settings):
                raise
            image_available = False
        # 以前弹窗里有「仍要开始」（allow_missing_pdf_component），这些页悄悄改用图像翻译或保留
        # 原样（反馈 #40）。现在出路说清楚：去装组件，或这次全部用图像翻译（pdf_image_route_once）。
        _check_pdf_component(files, settings, image_available=image_available)
        if not image_available:
            return
        if not settings.pdf.review_enabled:
            return
        # 逐页审核用轻度复核或统一与复核的主用连接（ROLE_PDF_REVIEW 是它的镜像），这里定下后
        # 整个任务都用它：先看轻度复核能不能识别图片，不能就换统一与复核，不打扰用户。
        _settle_light_review(settings, probe=not options.allow_known_review_failure)
        try:
            review_model = resolve_effective_model_config(
                settings, ROLE_PDF_REVIEW, check_capability=False
            )
        except Exception as exc:  # noqa: BLE001
            raise TaskInputError(
                f"逐页审核模型的设置不可用：{_model_config_reason(exc)}",
                reason=REASON_PDF_REVIEW_MODEL_MISSING,
                accept={"allow_skip_pdf_review": True},
            ) from exc
        if review_model.mode != "cloud" or not provider_supports_capability(
            review_model.provider, "vision_text"
        ):
            # 统一与复核的其他用途只要文字，这里看不了图不算配置错：这次跳过逐页审核即可。
            head = (
                "统一与复核当前用的是本地模型，看不了图，逐页审核用不了。"
                if review_model.mode != "cloud"
                else "统一与复核模型所在的服务商暂不支持看图请求，逐页审核用不了。"
            )
            raise TaskInputError(
                head + REVIEW_SKIP_CHOICES,
                reason=REASON_PDF_REVIEW_NO_IMAGE_INPUT,
                accept={"allow_skip_pdf_review": True},
            )
        if not review_model.model:
            raise TaskInputError(
                "已开启逐页审核，请先填写统一与复核模型的名称。",
                reason=REASON_PDF_REVIEW_MODEL_MISSING,
                accept={"allow_skip_pdf_review": True},
            )
        if not review_model.api_key:
            raise TaskInputError(
                "已开启逐页审核，请先给统一与复核模型填写 API 密钥。",
                reason=REASON_PDF_REVIEW_MODEL_MISSING,
                accept={"allow_skip_pdf_review": True},
            )
        # 发用户的页面之前，先确认审核模型能识别图片。没确认过（没测过，或换了模型、密钥、
        # 地址）就当场发一张小测试图，几秒钟；用户已经说了「仍用它审核」就不再测。
        verdict = image_input_verdict(settings, review_model)
        checked_now = False
        if not verdict and not options.allow_known_review_failure:
            verdict = _check_review_image_input(settings, review_model)
            checked_now = bool(verdict)
        if verdict == IMAGE_INPUT_NO:
            raise TaskInputError(
                "统一与复核模型看不了图，逐页审核用不了。" + REVIEW_SKIP_CHOICES,
                reason=REASON_PDF_REVIEW_NO_IMAGE_INPUT,
                accept={"allow_skip_pdf_review": True},
            )
        if verdict == IMAGE_INPUT_UNSEEN and not options.allow_known_review_failure:
            raise TaskInputError(
                "测试时统一与复核模型有回复，但没有读出测试图中的文字，图片可能没送到模型，审核结果不可信。"
                + REVIEW_SKIP_CHOICES,
                reason=REASON_PDF_REVIEW_IMAGE_UNSEEN,
                # 命令行 --yes 走更稳妥的「不审核」；界面上另有「仍用它审核」。
                accept={"allow_skip_pdf_review": True},
            )
        if checked_now and verdict == IMAGE_INPUT_YES:
            # 刚刚实测通过，比设置里那次「测试未通过」新，不再拿旧结论拦。
            return
        availability = str(settings.pdf_review_model_role.availability_status or "unknown")
        if availability == "unavailable" and not options.allow_known_review_failure:
            # 这一条是有出路的拦截（allow_known_review_failure 就是那条出路），界面必须
            # 拿它开一个带「仍要继续」按钮的弹窗，而不是弹一句两秒就没的提示。靠比对中文
            # 句子来认这种情况太脆，给它一个稳定的 reason。
            raise TaskInputError(
                "逐页审核模型上次的看图审核测试未通过；请重新测试、关闭审核，或确认继续。",
                # 界面认这个 reason 开弹窗，所以不改成通用的 needs_confirmation；
                # 命令行和 MCP 看 accept：跳过审核，不拿没通过测试的模型去审。
                reason="pdf_review_model_unavailable",
                accept={"allow_skip_pdf_review": True},
            )

    def snapshot(
        self, *, settings: AppSettings, files: list[Any], options: TaskOptions
    ) -> dict[str, object]:
        return {
            "pdf": settings.pdf.model_dump(mode="json"),
            "pdf_output": settings.pdf_output.model_dump(mode="json"),
            "selected_file_count": len(files),
            "pdf_file_count": sum(1 for item in files if getattr(item, "source_type", "pdf") == "pdf"),
            "image_file_count": sum(1 for item in files if getattr(item, "source_type", "pdf") == "image"),
            "tm": {"enabled": False},
        }

    def build_runner(self, request: RunnerRequest) -> Runner:
        settings = request.settings
        connection_chain = tuple(request.connection_chains.get("translation") or ())
        profile_requester = None
        profile_concurrency = 1
        if getattr(settings.pdf, "smart_context", False):
            profile_requester = _document_profile_requester(
                settings,
                connection_chain,
            )
            profile_concurrency = _document_profile_concurrency(settings)
        inplace_hooks = None
        page_text_hooks = None
        if _inplace_enabled(settings):
            inplace_hooks = _inplace_hooks(
                settings,
                connection_chain,
                api_scheduler=request.api_schedulers.get("translation"),
            )
        else:
            page_text_hooks = _page_text_hooks(settings)
        from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner  # 用到时再加载（工作包 1.9）

        return PdfImageTranslationRunner(
            request.files,
            settings,
            source_root=request.source_root,
            key_overrides=request.key_overrides,
            api_scheduler=request.api_schedulers.get("image"),
            review_api_scheduler=request.api_schedulers.get("pdf_review"),
            resume_output_dir=request.options.resume_output_dir,
            batch_output_dir=request.options.batch_output_dir,
            profile_requester=profile_requester,
            profile_concurrency=profile_concurrency,
            inplace_hooks=inplace_hooks,
            page_text_hooks=page_text_hooks,
            connection_chain=connection_chain,
        )


# 开始前那次检查没得出结论的连接（键见 image_input_key）→ 当时的 time.monotonic()。
# 界面先「预检」再「开始」，两次都会走到这里；刚试过没结论就不再让用户多等一轮。
_INCONCLUSIVE_PROBES: dict[str, float] = {}
_INCONCLUSIVE_PROBE_QUIET_SECONDS = 120.0


def _settle_light_review(settings: AppSettings, *, probe: bool) -> None:
    """定下逐页审核用轻度复核还是统一与复核，只改这份设置。

    轻度复核没测过能不能识别图片，或上次测试、上次任务里没调通，就当场测一次：读对了用它，
    以前的失败作废；不能识别图片，或两次都没调通，改用统一与复核。只有这一次没测出结论
    （多半是网络）时不换。
    """
    if review_role_in_use(settings) != ROLE_LIGHT_REVIEW:
        return
    config = resolve_effective_model_config(settings, ROLE_PDF_REVIEW, check_capability=False)
    owner = settings.pdf_review_model_role
    failed_before = owner.availability_status == "unavailable"
    if image_input_verdict(settings, config) and not failed_before:
        return
    verdict = _check_review_image_input(settings, config) if probe else ""
    if verdict == IMAGE_INPUT_YES:
        owner.availability_status = "unknown"
    elif verdict or failed_before:
        settings.sync_review_with_cleaner(light=False)


def _check_review_image_input(settings: AppSettings, review_model: Any) -> str:
    """开始前当场确认审核模型能不能识别图片：yes / no / unseen；没有结论时是 ""。

    只试一次、最多等 30 秒。网络、密钥这类没结论的失败不拦，交给任务中的保底
    （连续两页不收图就不再审核）。有结论就存进设置，下次不再测。
    """
    from core.formats.pdf.pdf_review import (
        OpenAICompatiblePdfReviewClient,
        image_input_availability_message,
    )

    key = image_input_key(review_model)
    tried_at = _INCONCLUSIVE_PROBES.get(key)
    if tried_at is not None and time.monotonic() - tried_at < _INCONCLUSIVE_PROBE_QUIET_SECONDS:
        return ""
    client = OpenAICompatiblePdfReviewClient(timeout_seconds=PREFLIGHT_PROBE_TIMEOUT_SECONDS)
    probe = probe_image_input(
        lambda instructions, user_text, images: client.read_images(
            model_config=review_model,
            instructions=instructions,
            user_text=user_text,
            images=images,
        ),
        attempts=1,
    )
    if probe.result not in IMAGE_INPUT_RESULTS:
        logger.info("[PDF] 开始前没能确认审核模型能否识别图片，先开始，任务中再看。")
        _INCONCLUSIVE_PROBES[key] = time.monotonic()
        return ""
    _INCONCLUSIVE_PROBES.pop(key, None)
    save_image_input_verdict(
        review_model,
        probe.result,
        probe.message,
        settings=settings,
        role=ROLE_PDF_REVIEW,
        availability_message=image_input_availability_message(review_model.label, probe.result, probe.message),
    )
    return probe.result


def _check_pdf_component(files: list[Any], settings: AppSettings, *, image_available: bool) -> None:
    """按页自动选择里要用「PDF 处理组件」的页（图纸原位替换、文字页重新排版），本机没装时开始前就拦下。

    反馈 #33：A3 图纸要原位替换，没装组件；大幅面页又不改用图像翻译，一页没翻，任务跑完
    才失败。反馈 #40：弹窗里点了「仍要开始」，一页文字 PDF 悄悄退成图像翻译又失败。
    maple 2026-12-03 定的出路：
    * 设置了图像翻译模型：「去安装组件」或「用图像翻译继续」（这次全部用图像翻译）；
    * 没设置：「去安装组件」或去设置图像翻译模型，设好后再开始。
    「全部用图像翻译」不用组件，不拦。
    """
    if getattr(settings.pdf, "translation_route", "image") != "auto":
        return
    from core.formats.pdf.pdf_component import is_available

    if is_available(refresh=True):
        return
    from core.formats.pdf.pdf_component_needs import pdf_component_need

    need = pdf_component_need(files, settings.pdf, image_available=image_available)
    if not need.needed:
        return
    head = f"所选文件中有 {need.pages} 页要用「PDF 处理组件」，本机还没有安装。"
    if image_available:
        raise TaskInputError(
            head + "可以先安装组件；也可以这次全部用图像翻译，排版和清晰度不如原位替换和重新排版。",
            reason=REASON_PDF_COMPONENT_MISSING,
            accept={"pdf_image_route_once": True},
        )
    raise TaskInputError(
        head + "可以先安装组件；或者先设置图像翻译模型，再全部用图像翻译。",
        reason=REASON_PDF_COMPONENT_MISSING_NO_IMAGE,
    )


def _inplace_enabled(settings: AppSettings) -> bool:
    """翻译方式是按页自动选择（要用文本翻译模型）。"""
    return getattr(settings.pdf, "translation_route", "auto") != "image"


def _page_text_hooks(settings: AppSettings):
    """「全部用图像翻译」时，整页图像翻译前先读字、翻好（core/pdf_page_text_list.py）用的文本翻译
    模型和文字识别组件：与原位替换同一套（_inplace_hooks）。文本翻译模型没设置时也照常建，用到时
    翻译失败，这一页照旧只给图像模型翻译要求；建不起来就不先翻。

    「全部用图像翻译」的任务不算占用文本翻译模型（core/model_api_identity.py），任务里没有它的
    备用连接，这里按设置取：主连接连不上时也换到备用。"""
    try:
        pool = list_effective_role_connections(settings, ROLE_TRANSLATION)
        return _inplace_hooks(settings, tuple(conn.id for conn in allocate_connection(pool).candidates))
    except Exception as exc:  # noqa: BLE001 - the image pages still go out with the plain request
        logger.debug(f"[PDF] 整页图像翻译先翻文字：文本翻译回调建不起来：{exc!r}")
        return None


def _validate_image_model(settings: AppSettings) -> None:
    try:
        image_model = resolve_effective_model_config(settings, ROLE_IMAGE)
    except Exception as exc:  # noqa: BLE001 - give UI the resolved contract error.
        raise TaskInputError(
            f"图像翻译模型的设置不可用：{_model_config_reason(exc)}",
            reason=REASON_IMAGE_MODEL_MISSING,
        ) from exc
    if not image_model.model:
        raise TaskInputError(
            "请先填写图像翻译模型的名称。", reason=REASON_IMAGE_MODEL_MISSING
        )
    if not provider_supports_capability(image_model.provider, "image"):
        raise TaskInputError(
            unsupported_capability_message(
                "图像翻译模型", image_model.provider, "image"
            ),
            reason=REASON_IMAGE_MODEL_MISSING,
        )
    if image_model.mode == "cloud" and not image_model.api_key:
        raise TaskInputError(
            "图像翻译模型还没有填写 API 密钥。", reason=REASON_IMAGE_MODEL_MISSING
        )


def _inplace_hooks(settings: AppSettings, connection_ids: tuple[str, ...], *, api_scheduler: Any = None):
    """「原位替换文字（Beta）」：文本翻译模型 + 可选的文字识别组件。

    引擎在第一次用到时才建（在任务线程里，拿任务开始时的密钥快照）。引擎、分批请求
    和记忆库的接线在 core/text_translation_service.py，与 CAD 共用。
    """
    from core.formats.pdf.ocr_engine import resolve_tesseract, tesseract_languages
    from core.formats.pdf.pdf_vector import InplaceHooks
    from core.formats.pdf.ppocr_component import make_reader
    from core.formats.pdf.pdf_vector.classify import target_language_name
    from core.text_translation_service import TextTranslationService
    from engines.base_engine import engine_supports_chat

    smart_mode = bool(getattr(settings.pdf, "smart_context", False))
    target_lang = str(settings.pdf.target_lang or settings.target_lang or "zh")
    service = TextTranslationService(
        settings,
        surface_key="pdf",
        # 速率与重试按「翻译参数 → PDF → 文字翻译」（core/surface_rate.py）。
        rate_surface="pdf_text",
        # 原位替换译成 PDF 页选的目标语言（提示词见 core/pdf_vector/classify.py）。
        target_lang=target_lang,
        source_lang="auto",
        connection_ids=connection_ids,
        # 与 Excel / Word 同一个并发调度器：被中转站限流（429）时自动降速、退避后重发
        # 同一批。以前没接，429 第一次就整批放弃，中译英一整份几十秒就「全部失败」。
        api_scheduler=api_scheduler,
        marked_in="pdf_pages",
        smart_mode=smart_mode,
    )

    from core.engine_dispatcher import TranslationBatchRunStats
    from core.nothing_translated import failed_request_reason

    failure = {"reason": ""}
    term_pages: set[tuple[str, str]] = set()
    term_lock = threading.Lock()

    def claim_page(key: tuple[str, str]) -> bool:
        with term_lock:
            if key in term_pages:
                return False
            term_pages.add(key)
            return True

    def translate(texts: list[str], prompt: str, should_stop=None, term_session=None,
                  request_callback=None, error_callback=None, resend_unchanged=None, stats=None,
                  source_lang=None, extra_check=None, review_contexts=None, wrap_engine=None) -> dict:
        # 页面自己拼提示词。接口放弃、停止时没发出去的条目不在结果里：页面再试一次，仍
        # 没有就记为「未获得译文」、列进这一页的复核清单，与 CAD 一致；原样返回的才可能是
        # 模型有意保留原文（core/translation_core/page_send.py translate_with_retry）。
        # request_callback 收逐批的发出与返回：PDF 任务据此写逐批日志、按返回条数推进进度。
        # resend_unchanged：哪一批先回来就先补问那一批原样退回的词，不等其它批次。
        # stats：这一页的批次重试和降速次数，PDF 报告据此计数。
        # source_lang：这一页认出的原文语种，引擎的任务说明里写「从中文译成法文」而不是「从 auto」。
        # wrap_engine：续译记账包在引擎上，每一批回来就记（core/translation_core/page_flow.py）。
        # failure：最近一次请求失败的原因，送去翻译的全部失败时写进文件的失败提示。
        stats = stats if stats is not None else TranslationBatchRunStats()
        prepare = prepare_page_terms.get()
        if smart_mode and prepare is not None and term_session is not None:
            # 定词在后台线程里问：引擎和等待都在这里（页的线程）先取好。
            page, engine = waiting_requests(), service.engine()
            prepare(texts, term_session,
                    lambda: make_term_picker(settings, engine, target_lang=target_lang, wrap=page and page.engine),
                    should_stop or (lambda: False),
                    claim_page if page is None else lambda key: page.claim(key, claim_page))
        result = service.translate(texts, prompt=prompt, should_stop=should_stop, term_session=term_session,
                                   request_callback=request_callback, error_callback=error_callback,
                                   resend_unchanged=resend_unchanged, stats=stats, source_lang=source_lang,
                                   extra_check=extra_check, review_contexts=review_contexts,
                                   single_attempt=single_attempt.get(),
                                   engine=wrap_engine(service.engine()) if wrap_engine is not None else None)
        failure["reason"] = failed_request_reason(stats) or failure["reason"]
        return result

    setattr(translate, "amount_review", service.amount_review)

    profile = None
    if smart_mode:
        def profile(texts: list[str]) -> str:
            if not engine_supports_chat(service.engine()):
                return ""
            return service.document_profile(texts, target_language=target_language_name(target_lang))

    # 记忆库与 Excel / Word 同一套规则（core.term_session）；语言对按每页识别的原文语种定。
    memory = service.term_memory(target_lang=target_lang, lang_pairs=())

    # 段落重排（BabelDOC）：它拼好的提示词原样发给文本翻译模型，系统消息用内置规则 + 补充要求。
    # 不支持单次对话的引擎（机器翻译接口）不能用它，可提取文字的页改走转 Word。
    def chat(system: str, user: str) -> str:
        return service.engine().chat(system, user)

    def fixed_terms(source_path: str) -> list[tuple[str, str]]:
        from core.formats.pdf.pdf_babeldoc_pages import fixed_glossary

        return fixed_glossary(target_lang, list(service.memory_pairs), source_path)

    def text_requirements(source_path: str) -> object:
        model = resolve_effective_model_config(settings, ROLE_TRANSLATION)
        entries = TermIndex.load(target_lang, file_paths=[source_path]).entries
        # 自动存下的词条每翻一页都会变，不是用户改的要求。
        terms = sorted([e.lang_pair, e.source, e.target, e.usage, e.note] for e in entries if e.origin == ORIGIN_MANUAL)
        return [str(model.provider), model.model, service.system_prompt(), terms]

    exe = resolve_tesseract()
    return InplaceHooks(
        translate=translate,
        profile=profile,
        tesseract=str(exe) if exe else None,
        tesseract_languages=tesseract_languages(exe) if exe else None,
        # 装了中文识别模型时中文、日文、西文的线条字都用它认（core.ppocr_component）。
        ocr_reader=make_reader(),
        source_lang="auto",
        ocr_wanted=True,
        memory=memory,
        last_failure_reason=lambda: failure["reason"],
        chat=chat,
        chat_supported=lambda: engine_supports_chat(service.engine()),
        chat_system_prompt=service.system_prompt(),
        fixed_terms=fixed_terms,
        text_requirements=text_requirements,
        chat_concurrency=max(1, int(service.rate.initial_concurrency)),
        chat_retries=max(0, int(service.rate.request_retry)),
        text_service=service,
    )

    try:
        return bool(engine_supports_chat(service.engine()))
    except Exception as exc:  # noqa: BLE001 - no engine: the pages go to Word, which reports the error
        logger.debug(f"[PDF] 段落重排：文本翻译引擎建不起来：{exc!r}")
        return False


def _document_profile_concurrency(settings: AppSettings) -> int:
    """几份 PDF 的文档说明同时请求几个：沿用 PDF 文字翻译的同时请求数；本地模型一次一个。"""
    if settings_runs_locally(settings):
        return 1
    try:
        from core.surface_rate import resolve_surface_rate

        return max(1, int(resolve_surface_rate(settings, "pdf_text").initial_concurrency))
    except Exception as exc:  # noqa: BLE001 - fall back to one at a time.
        logger.debug(f"[PDF] 读取文本翻译模型并发设置失败：{exc!r}")
        return 1


def _document_profile_requester(settings: AppSettings, connection_ids: tuple[str, ...]):
    """「自动识别场景」：用文本翻译模型（不是生图模型）读 PDF 文字层、写文档说明。

    引擎在第一次用到时才建，并在任务线程里建，这样拿到的是任务开始时的密钥快照；
    建不起来（没配文本翻译模型）就记一行日志、不写说明，PDF 照常翻译。
    """
    from core.document_profile import request_document_profile
    from core.engine_dispatcher import build_role_engine
    from engines.base_engine import engine_supports_chat

    target_language = get_target_lang_display(
        settings.pdf.target_lang,
        settings.custom_target_langs,
        include_optional=True,
    )
    state: dict[str, Any] = {}
    # 几份 PDF 同时请求说明时，引擎只建一次。
    engine_lock = threading.Lock()

    def requester(texts: list[str], log) -> str:
        with engine_lock:
            if "engine" not in state:
                try:
                    engine = build_role_engine(settings, "translation", connection_ids=connection_ids)
                except Exception as exc:  # noqa: BLE001 - the description is optional.
                    logger.debug(f"[PDF] 自动识别场景：建文档翻译引擎失败：{exc!r}")
                    engine = None
                state["engine"] = engine if engine is not None and engine_supports_chat(engine) else None
                if state["engine"] is None:
                    log("WARN", "自动识别场景：文本翻译模型不可用，不生成文档说明，PDF 照常翻译")
            engine = state["engine"]
        if engine is None:
            return ""
        return request_document_profile(waiting_engine(engine).chat, texts, target_language=target_language, log=log)

    return requester
